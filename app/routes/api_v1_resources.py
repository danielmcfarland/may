"""REST API v1 for everything the web interface does beyond the core logs.

Vehicles, fuel, expenses, trips, charging and tire sets live in
``app/routes/api.py``. This module adds the rest of the web interface:
reminders, maintenance schedules, recurring expenses, notes, mileage
allowances, odometer readings, parts, documents, receipts and photos, fuel
stations, trip templates and the trip report, garages, vehicle sharing and
archiving, statistics, the timeline, the dashboard, search, the account's own
preferences and, for administrators, user accounts.

The routes are attached to the ``api`` blueprint, so they share its key
authentication, its ``/api/v1`` prefix and its error format. Every write
endpoint is listed in ``app.permissions.ENDPOINT_SCOPES`` so the account's
role applies to it exactly as it does to the matching web page; URL
parameters use the names ``app.permissions.request_vehicles`` knows
(``reminder_id``, ``note_id`` and so on), so a garage viewer cannot change a
garage vehicle's records through the API either.
"""
import dataclasses
import mimetypes
import os
import uuid
from datetime import date, timedelta

from flask import current_app, jsonify, request, send_from_directory, url_for
from sqlalchemy import func, or_
from werkzeug.utils import secure_filename

from app import db
from app.models import (
    Attachment, ChargingSession, Document, Expense, FuelLog, FuelPriceHistory, FuelStation, Garage,
    GarageMember, MaintenanceEvent, MaintenanceSchedule, MileageAllowance, Note, OdometerReading,
    RecurringExpense, Reminder, Trip, TripTemplate, User, Vehicle, VehiclePart,
    DOCUMENT_TYPES, EXPENSE_CATEGORIES, FUEL_TYPES, MAINTENANCE_EXPENSE_CATEGORIES, MAINTENANCE_TYPES,
    PART_TYPES, RECURRENCE_OPTIONS, REMINDER_TYPES, ROLE_EDITOR, ROLE_WRITE_SCOPES, TREAD_UNITS,
    TRIP_PURPOSES, USER_ROLES, VEHICLE_SPEC_TYPES, VEHICLE_TYPES, TRACKING_UNITS, ODOMETER_UNITS,
    _add_months_keeping_month_end,
)
from app.routes.api import (
    bp, api_auth_required, get_api_user, _api_error, _api_date, _api_number, _api_vehicle,
)

#: Recurring expense frequencies, as the web form offers them.
RECURRING_FREQUENCIES = ('weekly', 'biweekly', 'monthly', 'quarterly', 'biannual', 'yearly')

#: Gallery photos and receipts are checked by content as well as extension.
PHOTO_EXTENSIONS = {'png', 'jpg', 'jpeg', 'gif', 'webp'}
RECEIPT_EXTENSIONS = PHOTO_EXTENSIONS | {'pdf'}

START_PAGES = ('dashboard', 'vehicles', 'fuel', 'fuel_quick', 'expenses', 'reminders', 'maintenance',
               'recurring', 'documents', 'stations', 'trips', 'charging', 'allowance', 'notes')
NOTIFICATION_METHODS = ('email', 'webhook', 'ntfy', 'pushover', 'none')
MENU_FIELDS = ('vehicles', 'fuel', 'expenses', 'reminders', 'maintenance', 'recurring', 'documents',
               'stations', 'trips', 'charging', 'notes', 'allowance', 'tires')

SEARCH_LIMIT = 50


# =============================================================================
# Shared helpers
# =============================================================================

def _body():
    """The JSON object sent with the request, or None."""
    data = request.get_json(silent=True)
    return data if isinstance(data, dict) and data else None


def _no_body():
    return _api_error('JSON body required', 'invalid_request')


def _not_found(what):
    return _api_error(f'{what} not found or access denied', 'not_found', 404)


def _visible_ids(user):
    return {vehicle.id for vehicle in user.get_all_vehicles()}


def _vehicle(vehicle_id, user):
    """The vehicle if the user can see it, else None (404s if missing)."""
    vehicle = db.get_or_404(Vehicle, vehicle_id)
    return vehicle if vehicle.id in _visible_ids(user) else None


def _record(model, record_id, user):
    """A vehicle-owned record if the user can see its vehicle, else None."""
    row = db.get_or_404(model, record_id)
    return row if row.vehicle_id in _visible_ids(user) else None


def _vehicle_filter(user, vehicle_id=None):
    """Visible vehicle ids, narrowed to ``vehicle_id`` (from the URL) or
    ``?vehicle_id=`` when given.

    Returns (ids, error_response).
    """
    ids = _visible_ids(user)
    if vehicle_id is None:
        vehicle_id = request.args.get('vehicle_id')
    if vehicle_id in (None, ''):
        return ids, None
    try:
        vehicle_id = int(vehicle_id)
    except ValueError:
        return None, _api_error('vehicle_id must be an integer')
    if vehicle_id not in ids:
        return None, _not_found('Vehicle')
    return {vehicle_id}, None


def _page(query):
    """Apply ``limit``/``offset`` query parameters; returns (rows, meta)."""
    limit = max(min(request.args.get('limit', 100, type=int), 500), 1)
    offset = max(request.args.get('offset', 0, type=int), 0)
    total = query.count()
    rows = query.offset(offset).limit(limit).all()
    return rows, {'count': len(rows), 'total': total, 'limit': limit, 'offset': offset}


def _iso(value):
    return value.isoformat() if value is not None else None


def _query_date(name):
    """An optional YYYY-MM-DD query parameter; raises ValueError naming it."""
    value = request.args.get(name)
    return _api_date(value, name) if value else None


# Field parsers. Each takes the raw JSON value and the field name and returns
# the value to store, or raises ValueError with a message naming the field.

def _text(max_length=None, required=False):
    def parse(value, field):
        if value is None or value == '':
            if required:
                raise ValueError(f'{field} is required')
            return None
        if not isinstance(value, str):
            raise ValueError(f'{field} must be a string')
        value = value.strip()
        if required and not value:
            raise ValueError(f'{field} is required')
        if max_length and len(value) > max_length:
            raise ValueError(f'{field} must be at most {max_length} characters')
        return value or None
    return parse


def _choice(options, nullable=False):
    options = [value for value, *_rest in options] if options and isinstance(options[0], tuple) else list(options)

    def parse(value, field):
        if nullable and value in (None, ''):
            return None
        if value not in options:
            raise ValueError(f'{field} must be one of: {", ".join(options)}')
        return value
    return parse


def _date(required=False):
    def parse(value, field):
        if value in (None, ''):
            if required:
                raise ValueError(f'{field} is required')
            return None
        return _api_date(value, field)
    return parse


def _number(maximum=None, required=False):
    def parse(value, field):
        if value in (None, '') and required:
            raise ValueError(f'{field} is required')
        return _api_number(value, field, maximum=maximum)
    return parse


def _integer(minimum=0, maximum=None, nullable=True):
    def parse(value, field):
        if value in (None, ''):
            if nullable:
                return None
            raise ValueError(f'{field} is required')
        if isinstance(value, bool):
            raise ValueError(f'{field} must be a whole number')
        try:
            number = int(value)
        except (TypeError, ValueError):
            raise ValueError(f'{field} must be a whole number')
        if number != value and not isinstance(value, str):
            raise ValueError(f'{field} must be a whole number')
        if number < minimum or (maximum is not None and number > maximum):
            limit = f' and at most {maximum}' if maximum is not None else ''
            raise ValueError(f'{field} must be at least {minimum}{limit}')
        return number
    return parse


def _boolean(value, field):
    if not isinstance(value, bool):
        raise ValueError(f'{field} must be true or false')
    return value


def _apply(row, data, spec, required=()):
    """Copy the fields of ``spec`` present in ``data`` onto ``row``.

    ``required`` names fields that must be present (on create). Raises
    ValueError for the first bad or missing value.
    """
    for field in required:
        if data.get(field) in (None, ''):
            raise ValueError(f'{field} is required')
    for field, parse in spec.items():
        if field in data:
            setattr(row, field, parse(data[field], field))


def _upload_folder():
    return current_app.config['UPLOAD_FOLDER']


def _delete_file(filename):
    if not filename:
        return
    path = os.path.join(_upload_folder(), filename)
    if os.path.exists(path):
        os.remove(path)


def _save_upload(file, allowed, prefix=''):
    """Validate and store an uploaded file; returns (filename, error message)."""
    from app.security import validate_file_upload
    if not file or not file.filename:
        return None, 'a file is required in the multipart field "file"'
    if allowed <= RECEIPT_EXTENSIONS:
        valid, error, _mime = validate_file_upload(file, allowed)
        if not valid:
            return None, error
    else:
        extension = file.filename.rsplit('.', 1)[1].lower() if '.' in file.filename else ''
        if extension not in allowed:
            return None, 'file type must be one of: ' + ', '.join(sorted(allowed))
    original = secure_filename(file.filename) or 'upload'
    filename = f'{prefix}{uuid.uuid4().hex}_{original}'
    file.save(os.path.join(_upload_folder(), filename))
    return filename, None


def _send_upload(filename, download_name, as_attachment=True):
    if not filename or not os.path.exists(os.path.join(_upload_folder(), filename)):
        return _api_error('The file is missing from storage', 'not_found', 404)
    mimetype = mimetypes.guess_type(download_name or filename)[0] or 'application/octet-stream'
    response = send_from_directory(_upload_folder(), filename, mimetype=mimetype,
                                   download_name=download_name, as_attachment=as_attachment)
    response.headers['Cache-Control'] = 'private, no-store'
    response.headers['X-Content-Type-Options'] = 'nosniff'
    return response


def _vocabulary(options):
    # The same shape as the older /categories and /trip-purposes lists.
    return [{'id': value, 'name': str(label)} for value, label in options]


# =============================================================================
# Reference data
# =============================================================================

_VOCABULARIES = {
    'reminder-types': ('reminder_types', REMINDER_TYPES),
    'recurrence-options': ('recurrence_options', RECURRENCE_OPTIONS),
    'maintenance-types': ('maintenance_types', MAINTENANCE_TYPES),
    'document-types': ('document_types', DOCUMENT_TYPES),
    'part-types': ('part_types', PART_TYPES),
    'vehicle-types': ('vehicle_types', VEHICLE_TYPES),
    'fuel-types': ('fuel_types', FUEL_TYPES),
    'tracking-units': ('tracking_units', TRACKING_UNITS),
    'odometer-units': ('odometer_units', ODOMETER_UNITS),
    'spec-types': ('spec_types', VEHICLE_SPEC_TYPES),
    'recurring-frequencies': ('frequencies', [(value, value) for value in RECURRING_FREQUENCIES]),
    'user-roles': ('roles', USER_ROLES),
}


@bp.route('/v1/<any(' + ', '.join(f'"{name}"' for name in _VOCABULARIES) + '):vocabulary>',
          methods=['GET'])
@api_auth_required
def api_vocabulary(vocabulary):
    """The values a field accepts, with display labels in the key owner's language."""
    key, options = _VOCABULARIES[vocabulary]
    return jsonify({key: _vocabulary(options)})


# =============================================================================
# Reminders
# =============================================================================

def _api_reminder(reminder):
    data = reminder.to_dict()
    data.update({
        'recurrence_interval': reminder.recurrence_interval or 1,
        'notify_days_before': reminder.notify_days_before,
        'completed_at': _iso(reminder.completed_at),
        'maintenance_schedule_id': reminder.maintenance_schedule_id,
        'updated_at': _iso(reminder.updated_at),
    })
    return data


REMINDER_FIELDS = {
    'title': _text(100, required=True),
    'description': _text(),
    'reminder_type': _choice(REMINDER_TYPES),
    'due_date': _date(required=True),
    'recurrence': _choice(RECURRENCE_OPTIONS),
    'recurrence_interval': _integer(minimum=1, maximum=1000, nullable=False),
    'notify_days_before': _integer(minimum=0, maximum=3650, nullable=False),
}


@bp.route('/v1/reminders', methods=['GET'])
@bp.route('/v1/vehicles/<int:vehicle_id>/reminders', methods=['GET'])
@api_auth_required
def api_list_reminders(vehicle_id=None):
    """List reminders across the user's vehicles, soonest first.

    Query parameters: vehicle_id, type, completed ('true' for completed only,
    'all' for both; open reminders by default), limit, offset.
    """
    ids, error = _vehicle_filter(get_api_user(), vehicle_id)
    if error:
        return error
    query = Reminder.query.filter(Reminder.vehicle_id.in_(ids))
    completed = request.args.get('completed', 'false').lower()
    if completed in ('true', '1'):
        query = query.filter(Reminder.is_completed.is_(True))
    elif completed != 'all':
        query = query.filter(or_(Reminder.is_completed.is_(False), Reminder.is_completed.is_(None)))
    if request.args.get('type'):
        query = query.filter(Reminder.reminder_type == request.args['type'])
    rows, meta = _page(query.order_by(Reminder.due_date, Reminder.id))
    return jsonify({'reminders': [_api_reminder(r) for r in rows], **meta})



@bp.route('/v1/vehicles/<int:vehicle_id>/reminders', methods=['POST'])
@api_auth_required
def api_create_reminder(vehicle_id):
    """Create a reminder. Required: title, reminder_type, due_date."""
    user = get_api_user()
    if _vehicle(vehicle_id, user) is None:
        return _not_found('Vehicle')
    data = _body()
    if data is None:
        return _no_body()
    reminder = Reminder(vehicle_id=vehicle_id, user_id=user.id, recurrence='none',
                        recurrence_interval=1, notify_days_before=7)
    try:
        _apply(reminder, data, REMINDER_FIELDS, required=('title', 'reminder_type', 'due_date'))
    except ValueError as exc:
        return _api_error(str(exc))
    db.session.add(reminder)
    db.session.commit()
    return jsonify(_api_reminder(reminder)), 201


@bp.route('/v1/reminders/<int:reminder_id>', methods=['GET'])
@api_auth_required
def api_get_reminder(reminder_id):
    reminder = _record(Reminder, reminder_id, get_api_user())
    if reminder is None:
        return _not_found('Reminder')
    return jsonify(_api_reminder(reminder))


@bp.route('/v1/reminders/<int:reminder_id>', methods=['PUT', 'PATCH'])
@api_auth_required
def api_update_reminder(reminder_id):
    reminder = _record(Reminder, reminder_id, get_api_user())
    if reminder is None:
        return _not_found('Reminder')
    data = _body()
    if data is None:
        return _no_body()
    try:
        _apply(reminder, data, REMINDER_FIELDS)
    except ValueError as exc:
        db.session.rollback()
        return _api_error(str(exc))
    db.session.commit()
    return jsonify(_api_reminder(reminder))


@bp.route('/v1/reminders/<int:reminder_id>', methods=['DELETE'])
@api_auth_required
def api_delete_reminder(reminder_id):
    reminder = _record(Reminder, reminder_id, get_api_user())
    if reminder is None:
        return _not_found('Reminder')
    db.session.delete(reminder)
    db.session.commit()
    return jsonify({'success': True, 'message': 'Reminder deleted'})


@bp.route('/v1/reminders/<int:reminder_id>/complete', methods=['POST'])
@api_auth_required
def api_complete_reminder(reminder_id):
    """Mark a reminder done; a recurring one gets its next occurrence created."""
    from app.routes.reminders import complete_reminder
    reminder = _record(Reminder, reminder_id, get_api_user())
    if reminder is None:
        return _not_found('Reminder')
    existing = {r.id for r in Reminder.query.filter_by(vehicle_id=reminder.vehicle_id).all()}
    complete_reminder(reminder)
    db.session.commit()
    created = Reminder.query.filter(Reminder.vehicle_id == reminder.vehicle_id,
                                    Reminder.id.notin_(existing)).first()
    return jsonify({'reminder': _api_reminder(reminder),
                    'next_reminder': _api_reminder(created) if created else None})


@bp.route('/v1/reminders/<int:reminder_id>/uncomplete', methods=['POST'])
@api_auth_required
def api_uncomplete_reminder(reminder_id):
    reminder = _record(Reminder, reminder_id, get_api_user())
    if reminder is None:
        return _not_found('Reminder')
    reminder.is_completed = False
    reminder.completed_at = None
    db.session.commit()
    return jsonify(_api_reminder(reminder))


# =============================================================================
# Maintenance schedules
# =============================================================================

def _api_schedule(schedule, current_odometer=None):
    if current_odometer is None:
        current_odometer = schedule.vehicle.get_last_odometer()
    return {
        'id': schedule.id,
        'vehicle_id': schedule.vehicle_id,
        'name': schedule.name,
        'maintenance_type': schedule.maintenance_type,
        'description': schedule.description,
        'interval_km': schedule.interval_km,
        'interval_miles': schedule.interval_miles,
        'interval_hours': schedule.interval_hours,
        'interval_months': schedule.interval_months,
        'last_performed_date': _iso(schedule.last_performed_date),
        'last_performed_odometer': schedule.last_performed_odometer,
        'next_due_date': _iso(schedule.next_due_date),
        'next_due_odometer': schedule.next_due_odometer,
        'estimated_cost': schedule.estimated_cost,
        'auto_remind': bool(schedule.auto_remind),
        'remind_days_before': schedule.remind_days_before,
        'is_active': bool(schedule.is_active),
        'is_due': bool(schedule.is_due(current_odometer)),
        'is_due_soon': bool(schedule.is_due_soon(current_odometer)),
        'created_at': _iso(schedule.created_at),
        'updated_at': _iso(schedule.updated_at),
    }


def _api_event(event):
    data = event.to_dict()
    data.update({'id': event.id, 'vehicle_id': event.vehicle_id, 'schedule_id': event.schedule_id})
    return data


SCHEDULE_FIELDS = {
    'name': _text(100, required=True),
    'maintenance_type': _choice(MAINTENANCE_TYPES),
    'description': _text(),
    'interval_km': _integer(minimum=1),
    'interval_miles': _integer(minimum=1),
    'interval_hours': _integer(minimum=1),
    'interval_months': _integer(minimum=1, maximum=1200),
    'estimated_cost': _number(),
    'auto_remind': _boolean,
    'remind_days_before': _integer(minimum=0, maximum=3650, nullable=False),
    'last_performed_date': _date(),
    'last_performed_odometer': _number(),
    'is_active': _boolean,
}


@bp.route('/v1/maintenance', methods=['GET'])
@bp.route('/v1/vehicles/<int:vehicle_id>/maintenance', methods=['GET'])
@api_auth_required
def api_list_maintenance(vehicle_id=None):
    """List maintenance schedules, soonest due first.

    Query parameters: vehicle_id, active ('true' by default, 'false', 'all').
    """
    ids, error = _vehicle_filter(get_api_user(), vehicle_id)
    if error:
        return error
    query = MaintenanceSchedule.query.filter(MaintenanceSchedule.vehicle_id.in_(ids))
    active = request.args.get('active', 'true').lower()
    if active in ('true', '1'):
        query = query.filter(MaintenanceSchedule.is_active.is_(True))
    elif active in ('false', '0'):
        query = query.filter(MaintenanceSchedule.is_active.is_(False))
    schedules = query.order_by(MaintenanceSchedule.next_due_date, MaintenanceSchedule.id).all()
    odometers = {}
    for schedule in schedules:
        if schedule.vehicle_id not in odometers:
            odometers[schedule.vehicle_id] = schedule.vehicle.get_last_odometer()
    return jsonify({'schedules': [_api_schedule(s, odometers[s.vehicle_id]) for s in schedules],
                    'count': len(schedules)})



@bp.route('/v1/vehicles/<int:vehicle_id>/maintenance', methods=['POST'])
@api_auth_required
def api_create_maintenance(vehicle_id):
    """Create a maintenance schedule. Required: name, maintenance_type."""
    from app.routes.maintenance import _record_completion
    user = get_api_user()
    if _vehicle(vehicle_id, user) is None:
        return _not_found('Vehicle')
    data = _body()
    if data is None:
        return _no_body()
    schedule = MaintenanceSchedule(vehicle_id=vehicle_id, user_id=user.id, auto_remind=True,
                                   remind_days_before=14, is_active=True)
    try:
        _apply(schedule, data, SCHEDULE_FIELDS, required=('name', 'maintenance_type'))
    except ValueError as exc:
        return _api_error(str(exc))
    db.session.add(schedule)
    db.session.flush()
    schedule.calculate_next_due()
    if not schedule.next_due_date and schedule.interval_months:
        schedule.next_due_date = _add_months_keeping_month_end(date.today(), schedule.interval_months)
    _record_completion(schedule, user.id)
    db.session.commit()
    return jsonify(_api_schedule(schedule)), 201


@bp.route('/v1/maintenance/<int:schedule_id>', methods=['GET'])
@api_auth_required
def api_get_maintenance(schedule_id):
    schedule = _record(MaintenanceSchedule, schedule_id, get_api_user())
    if schedule is None:
        return _not_found('Maintenance schedule')
    data = _api_schedule(schedule)
    data['history'] = [_api_event(e) for e in schedule.events.order_by(
        MaintenanceEvent.performed_date.desc(), MaintenanceEvent.id.desc()).all()]
    return jsonify(data)


@bp.route('/v1/maintenance/<int:schedule_id>', methods=['PUT', 'PATCH'])
@api_auth_required
def api_update_maintenance(schedule_id):
    from app.routes.maintenance import _record_completion
    user = get_api_user()
    schedule = _record(MaintenanceSchedule, schedule_id, user)
    if schedule is None:
        return _not_found('Maintenance schedule')
    data = _body()
    if data is None:
        return _no_body()
    _record_completion(schedule, user.id)
    try:
        _apply(schedule, data, SCHEDULE_FIELDS)
    except ValueError as exc:
        db.session.rollback()
        return _api_error(str(exc))
    schedule.calculate_next_due()
    for field in ('next_due_date', 'next_due_odometer'):
        # An explicit next due point overrides the calculated one.
        if field in data:
            try:
                setattr(schedule, field, (_date() if field == 'next_due_date' else _number())(data[field], field))
            except ValueError as exc:
                db.session.rollback()
                return _api_error(str(exc))
    _record_completion(schedule, user.id)
    db.session.commit()
    return jsonify(_api_schedule(schedule))


@bp.route('/v1/maintenance/<int:schedule_id>', methods=['DELETE'])
@api_auth_required
def api_delete_maintenance(schedule_id):
    from app.routes.maintenance import _record_completion
    user = get_api_user()
    schedule = _record(MaintenanceSchedule, schedule_id, user)
    if schedule is None:
        return _not_found('Maintenance schedule')
    _record_completion(schedule, user.id)
    db.session.delete(schedule)
    db.session.commit()
    return jsonify({'success': True, 'message': 'Maintenance schedule deleted'})


@bp.route('/v1/maintenance/<int:schedule_id>/complete', methods=['POST'])
@api_auth_required
def api_complete_maintenance(schedule_id):
    """Record a schedule as performed and roll its next due point on.

    Optional fields: performed_date (default today), odometer (default the
    vehicle's latest reading), create_expense (bool), actual_cost, vendor.
    """
    from app.routes.maintenance import mark_performed
    user = get_api_user()
    schedule = _record(MaintenanceSchedule, schedule_id, user)
    if schedule is None:
        return _not_found('Maintenance schedule')
    data = request.get_json(silent=True)
    data = data if isinstance(data, dict) else {}
    try:
        performed_date = _date()(data.get('performed_date'), 'performed_date') or date.today()
        odometer = _number()(data.get('odometer'), 'odometer')
        create_expense = _boolean(data.get('create_expense', False), 'create_expense')
        actual_cost = _number()(data.get('actual_cost'), 'actual_cost')
        vendor = _text(100)(data.get('vendor'), 'vendor')
    except ValueError as exc:
        return _api_error(str(exc))
    if odometer is None:
        odometer = schedule.vehicle.get_last_odometer()
    mark_performed(schedule, performed_date, odometer, user.id)

    expense = None
    if create_expense:
        cost = actual_cost if actual_cost is not None else (schedule.estimated_cost or 0)
        expense = Expense(
            vehicle_id=schedule.vehicle_id, user_id=user.id, date=performed_date,
            category=MAINTENANCE_EXPENSE_CATEGORIES.get(schedule.maintenance_type, 'maintenance'),
            description=schedule.name, cost=cost, odometer=schedule.last_performed_odometer,
            vendor=vendor, notes=f'From maintenance schedule: {schedule.name}',
        )
        db.session.add(expense)
    db.session.commit()
    return jsonify({'schedule': _api_schedule(schedule),
                    'expense': expense.to_dict() if expense else None})


@bp.route('/v1/vehicles/<int:vehicle_id>/maintenance/history', methods=['GET'])
@api_auth_required
def api_maintenance_history(vehicle_id):
    """Completed maintenance for a vehicle, newest first.

    Includes maintenance and service expenses that have no matching
    schedule event, as the web history page does (#385); those carry a
    ``source`` of ``expense`` and an ``expense_id``.
    """
    vehicle = _vehicle(vehicle_id, get_api_user())
    if vehicle is None:
        return _not_found('Vehicle')
    events = [dict(_api_event(e), source='schedule') for e in vehicle.maintenance_events.all()]
    known = {(e['name'], e['performed_date'], e['odometer']) for e in events}
    for expense in vehicle.expenses.filter(Expense.category.in_(('maintenance', 'service'))).all():
        key = (expense.description, _iso(expense.date), expense.odometer)
        if key not in known:
            events.append({'id': None, 'vehicle_id': vehicle.id, 'schedule_id': None,
                           'name': expense.description, 'maintenance_type': 'custom',
                           'performed_date': _iso(expense.date), 'odometer': expense.odometer,
                           'notes': expense.notes, 'created_at': _iso(expense.created_at),
                           'source': 'expense', 'expense_id': expense.id})
    events.sort(key=lambda e: (e['performed_date'] or '', e['id'] or 0), reverse=True)
    return jsonify({'events': events, 'count': len(events)})


# =============================================================================
# Recurring expenses
# =============================================================================

def _api_recurring(recurring):
    return {
        'id': recurring.id,
        'vehicle_id': recurring.vehicle_id,
        'name': recurring.name,
        'category': recurring.category,
        'description': recurring.description,
        'amount': recurring.amount,
        'vendor': recurring.vendor,
        'frequency': recurring.frequency,
        'start_date': _iso(recurring.start_date),
        'end_date': _iso(recurring.end_date),
        'last_generated': _iso(recurring.last_generated),
        'next_due': _iso(recurring.next_due),
        'auto_create': bool(recurring.auto_create),
        'notify_before_days': recurring.notify_before_days,
        'is_active': bool(recurring.is_active),
        'created_at': _iso(recurring.created_at),
    }


RECURRING_FIELDS = {
    'name': _text(100, required=True),
    'category': _choice(EXPENSE_CATEGORIES),
    'description': _text(200),
    'amount': _number(),
    'vendor': _text(100),
    'frequency': _choice(RECURRING_FREQUENCIES),
    'start_date': _date(required=True),
    'end_date': _date(),
    'next_due': _date(),
    'auto_create': _boolean,
    'notify_before_days': _integer(minimum=0, maximum=3650, nullable=False),
    'is_active': _boolean,
}


@bp.route('/v1/recurring-expenses', methods=['GET'])
@bp.route('/v1/vehicles/<int:vehicle_id>/recurring-expenses', methods=['GET'])
@api_auth_required
def api_list_recurring(vehicle_id=None):
    """List recurring expenses by next due date. Query parameter: vehicle_id."""
    ids, error = _vehicle_filter(get_api_user(), vehicle_id)
    if error:
        return error
    rows = RecurringExpense.query.filter(RecurringExpense.vehicle_id.in_(ids)).order_by(
        RecurringExpense.next_due.asc(), RecurringExpense.id).all()
    return jsonify({'recurring_expenses': [_api_recurring(r) for r in rows], 'count': len(rows)})



@bp.route('/v1/vehicles/<int:vehicle_id>/recurring-expenses', methods=['POST'])
@api_auth_required
def api_create_recurring(vehicle_id):
    """Create a recurring expense. Required: name, category, frequency, start_date."""
    user = get_api_user()
    if _vehicle(vehicle_id, user) is None:
        return _not_found('Vehicle')
    data = _body()
    if data is None:
        return _no_body()
    recurring = RecurringExpense(vehicle_id=vehicle_id, user_id=user.id, auto_create=True,
                                 notify_before_days=7, is_active=True)
    try:
        _apply(recurring, data, RECURRING_FIELDS,
               required=('name', 'category', 'frequency', 'start_date'))
    except ValueError as exc:
        return _api_error(str(exc))
    if 'next_due' not in data or recurring.next_due is None:
        recurring.next_due = recurring.start_date
    db.session.add(recurring)
    db.session.commit()
    return jsonify(_api_recurring(recurring)), 201


@bp.route('/v1/recurring-expenses/<int:recurring_id>', methods=['GET'])
@api_auth_required
def api_get_recurring(recurring_id):
    recurring = _record(RecurringExpense, recurring_id, get_api_user())
    if recurring is None:
        return _not_found('Recurring expense')
    return jsonify(_api_recurring(recurring))


@bp.route('/v1/recurring-expenses/<int:recurring_id>', methods=['PUT', 'PATCH'])
@api_auth_required
def api_update_recurring(recurring_id):
    """Update a recurring expense; send is_active false to pause it."""
    recurring = _record(RecurringExpense, recurring_id, get_api_user())
    if recurring is None:
        return _not_found('Recurring expense')
    data = _body()
    if data is None:
        return _no_body()
    try:
        _apply(recurring, data, RECURRING_FIELDS)
    except ValueError as exc:
        db.session.rollback()
        return _api_error(str(exc))
    db.session.commit()
    return jsonify(_api_recurring(recurring))


@bp.route('/v1/recurring-expenses/<int:recurring_id>', methods=['DELETE'])
@api_auth_required
def api_delete_recurring(recurring_id):
    recurring = _record(RecurringExpense, recurring_id, get_api_user())
    if recurring is None:
        return _not_found('Recurring expense')
    db.session.delete(recurring)
    db.session.commit()
    return jsonify({'success': True, 'message': 'Recurring expense deleted'})


@bp.route('/v1/recurring-expenses/<int:recurring_id>/generate', methods=['POST'])
@api_auth_required
def api_generate_recurring(recurring_id):
    """Create the expense for the next due period now and advance the schedule,
    as the web page's "generate" button does.

    Returns 409 ``conflict`` if the background processor claimed the same
    period at the same moment.
    """
    from app.services.recurring_processor import generate_expense_for_period
    recurring = _record(RecurringExpense, recurring_id, get_api_user())
    if recurring is None:
        return _not_found('Recurring expense')
    expense = generate_expense_for_period(recurring)
    if expense is None:
        return _api_error(f'{recurring.name} was already generated for this period', 'conflict', 409)
    db.session.commit()
    return jsonify({'expense': expense.to_dict(), 'recurring_expense': _api_recurring(recurring)}), 201


# =============================================================================
# Notes and mileage allowances
# =============================================================================

NOTE_FIELDS = {
    'date': _date(),
    'title': _text(200),
    'content': _text(required=True),
    'odometer': _number(),
}

ALLOWANCE_FIELDS = {
    'date': _date(),
    'description': _text(200),
    'distance': _number(),
    'rate_per_unit': _number(),
    'amount': _number(required=True),
}


def _crud_routes(name, model, fields, collection, label, required, scope_order, serialize=None):
    """Register list/create/get/update/delete routes for a simple vehicle record.

    ``name`` is the URL id parameter (it must be one the permission guard
    knows); ``collection`` the URL path segment; ``scope_order`` the field
    the lists are sorted by, newest first.
    """
    serialize = serialize or (lambda row: row.to_dict())
    singular = collection[:-1].replace('-', '_')

    def list_view(vehicle_id=None):
        ids, error = _vehicle_filter(get_api_user(), vehicle_id)
        if error:
            return error
        query = model.query.filter(model.vehicle_id.in_(ids))
        try:
            date_from, date_to = _query_date('date_from'), _query_date('date_to')
        except ValueError as exc:
            return _api_error(str(exc))
        if date_from:
            query = query.filter(model.date >= date_from)
        if date_to:
            query = query.filter(model.date <= date_to)
        rows, meta = _page(query.order_by(scope_order.desc(), model.id.desc()))
        return jsonify({collection.replace('-', '_'): [serialize(r) for r in rows], **meta})

    def create_view(vehicle_id):
        user = get_api_user()
        if _vehicle(vehicle_id, user) is None:
            return _not_found('Vehicle')
        data = _body()
        if data is None:
            return _no_body()
        row = model(vehicle_id=vehicle_id, user_id=user.id)
        try:
            _apply(row, data, fields, required=required)
        except ValueError as exc:
            return _api_error(str(exc))
        if row.date is None:
            row.date = date.today()
        db.session.add(row)
        db.session.commit()
        return jsonify(serialize(row)), 201

    def get_view(**kwargs):
        row = _record(model, kwargs[name], get_api_user())
        if row is None:
            return _not_found(label)
        return jsonify(serialize(row))

    def update_view(**kwargs):
        row = _record(model, kwargs[name], get_api_user())
        if row is None:
            return _not_found(label)
        data = _body()
        if data is None:
            return _no_body()
        try:
            _apply(row, data, fields)
            if row.date is None:
                raise ValueError('date cannot be empty')
        except ValueError as exc:
            db.session.rollback()
            return _api_error(str(exc))
        db.session.commit()
        return jsonify(serialize(row))

    def delete_view(**kwargs):
        row = _record(model, kwargs[name], get_api_user())
        if row is None:
            return _not_found(label)
        db.session.delete(row)
        db.session.commit()
        return jsonify({'success': True, 'message': f'{label} deleted'})

    decorated = api_auth_required
    bp.add_url_rule(f'/v1/{collection}', f'api_list_{collection.replace("-", "_")}',
                    decorated(list_view), methods=['GET'])
    bp.add_url_rule(f'/v1/vehicles/<int:vehicle_id>/{collection}',
                    f'api_list_vehicle_{collection.replace("-", "_")}', decorated(list_view), methods=['GET'])
    bp.add_url_rule(f'/v1/vehicles/<int:vehicle_id>/{collection}', f'api_create_{singular}',
                    decorated(create_view), methods=['POST'])
    bp.add_url_rule(f'/v1/{collection}/<int:{name}>', f'api_get_{singular}',
                    decorated(get_view), methods=['GET'])
    bp.add_url_rule(f'/v1/{collection}/<int:{name}>', f'api_update_{singular}',
                    decorated(update_view), methods=['PUT', 'PATCH'])
    bp.add_url_rule(f'/v1/{collection}/<int:{name}>', f'api_delete_{singular}',
                    decorated(delete_view), methods=['DELETE'])


_crud_routes('note_id', Note, NOTE_FIELDS, 'notes', 'Note', ('content',), Note.date)
_crud_routes('allowance_id', MileageAllowance, ALLOWANCE_FIELDS, 'allowances', 'Mileage allowance',
             ('amount',), MileageAllowance.date)


# =============================================================================
# Odometer readings
# =============================================================================

def _api_reading(reading):
    data = reading.to_dict()
    data.update({'id': reading.id, 'vehicle_id': reading.vehicle_id, 'created_at': _iso(reading.created_at)})
    return data


@bp.route('/v1/vehicles/<int:vehicle_id>/odometer-readings', methods=['GET'])
@api_auth_required
def api_list_odometer_readings(vehicle_id):
    """Standalone meter readings, newest first, plus the dated meter history
    built from every record with a reading (``history``), optionally limited
    with ``date_from``/``date_to``."""
    from app.services.mileage_history import history
    vehicle = _vehicle(vehicle_id, get_api_user())
    if vehicle is None:
        return _not_found('Vehicle')
    try:
        start, end = _query_date('date_from'), _query_date('date_to')
    except ValueError as exc:
        return _api_error(str(exc))
    if start and end and start > end:
        start, end = end, start
    readings = vehicle.odometer_readings.order_by(OdometerReading.date.desc(), OdometerReading.id.desc()).all()
    return jsonify({'odometer_readings': [_api_reading(r) for r in readings], 'count': len(readings),
                    'unit': vehicle.get_effective_odometer_unit(), 'history': history(vehicle, start, end)})


@bp.route('/v1/vehicles/<int:vehicle_id>/odometer-readings', methods=['POST'])
@api_auth_required
def api_create_odometer_reading(vehicle_id):
    """Record a meter reading. Required: date (not in the future), reading."""
    user = get_api_user()
    if _vehicle(vehicle_id, user) is None:
        return _not_found('Vehicle')
    data = _body()
    if data is None:
        return _no_body()
    try:
        day = _date(required=True)(data.get('date'), 'date')
        reading = _number(maximum=99999999, required=True)(data.get('reading'), 'reading')
        notes = _text(2000)(data.get('notes'), 'notes')
    except ValueError as exc:
        return _api_error(str(exc))
    if day > date.today():
        return _api_error('date cannot be in the future')
    row = OdometerReading(vehicle_id=vehicle_id, user_id=user.id, date=day, reading=reading, notes=notes)
    db.session.add(row)
    db.session.commit()
    return jsonify(_api_reading(row)), 201


@bp.route('/v1/odometer-readings/<int:reading_id>', methods=['DELETE'])
@api_auth_required
def api_delete_odometer_reading(reading_id):
    reading = _record(OdometerReading, reading_id, get_api_user())
    if reading is None:
        return _not_found('Odometer reading')
    db.session.delete(reading)
    db.session.commit()
    return jsonify({'success': True, 'message': 'Odometer reading deleted'})


# =============================================================================
# Parts
# =============================================================================

PART_FIELDS = {
    'name': _text(100, required=True),
    'part_type': _choice(PART_TYPES),
    'specification': _text(200),
    'quantity': _number(),
    'unit': _text(20),
    'part_number': _text(100),
    'supplier_url': _text(500),
    'notes': _text(),
}


@bp.route('/v1/vehicles/<int:vehicle_id>/parts', methods=['GET'])
@api_auth_required
def api_list_parts(vehicle_id):
    """A vehicle's parts list, by type and name."""
    vehicle = _vehicle(vehicle_id, get_api_user())
    if vehicle is None:
        return _not_found('Vehicle')
    parts = vehicle.parts.order_by(VehiclePart.part_type, VehiclePart.name).all()
    return jsonify({'parts': [p.to_dict() for p in parts], 'count': len(parts)})


@bp.route('/v1/vehicles/<int:vehicle_id>/parts', methods=['POST'])
@api_auth_required
def api_create_part(vehicle_id):
    """Add a part. Required: name, part_type."""
    user = get_api_user()
    if _vehicle(vehicle_id, user) is None:
        return _not_found('Vehicle')
    data = _body()
    if data is None:
        return _no_body()
    part = VehiclePart(vehicle_id=vehicle_id, user_id=user.id)
    try:
        _apply(part, data, PART_FIELDS, required=('name', 'part_type'))
    except ValueError as exc:
        return _api_error(str(exc))
    db.session.add(part)
    db.session.commit()
    return jsonify(part.to_dict()), 201


@bp.route('/v1/parts/<int:part_id>', methods=['GET'])
@api_auth_required
def api_get_part(part_id):
    part = _record(VehiclePart, part_id, get_api_user())
    if part is None:
        return _not_found('Part')
    return jsonify(part.to_dict())


@bp.route('/v1/parts/<int:part_id>', methods=['PUT', 'PATCH'])
@api_auth_required
def api_update_part(part_id):
    part = _record(VehiclePart, part_id, get_api_user())
    if part is None:
        return _not_found('Part')
    data = _body()
    if data is None:
        return _no_body()
    try:
        _apply(part, data, PART_FIELDS)
    except ValueError as exc:
        db.session.rollback()
        return _api_error(str(exc))
    db.session.commit()
    return jsonify(part.to_dict())


@bp.route('/v1/parts/<int:part_id>', methods=['DELETE'])
@api_auth_required
def api_delete_part(part_id):
    part = _record(VehiclePart, part_id, get_api_user())
    if part is None:
        return _not_found('Part')
    db.session.delete(part)
    db.session.commit()
    return jsonify({'success': True, 'message': 'Part deleted'})


# =============================================================================
# Documents
# =============================================================================

def _api_document(document):
    return {
        'id': document.id,
        'vehicle_id': document.vehicle_id,
        'title': document.title,
        'document_type': document.document_type,
        'description': document.description,
        'original_filename': document.original_filename,
        'file_type': document.file_type,
        'file_size': document.file_size,
        'issue_date': _iso(document.issue_date),
        'expiry_date': _iso(document.expiry_date),
        'reference_number': document.reference_number,
        'remind_before_expiry': bool(document.remind_before_expiry),
        'remind_days': document.remind_days,
        'is_expired': bool(document.is_expired()),
        'is_expiring_soon': bool(document.is_expiring_soon(document.remind_days or 30)),
        'download_url': url_for('api.api_download_document', document_id=document.id),
        'created_at': _iso(document.created_at),
        'updated_at': _iso(document.updated_at),
    }


DOCUMENT_FIELDS = {
    'title': _text(100, required=True),
    'document_type': _choice(DOCUMENT_TYPES),
    'description': _text(),
    'reference_number': _text(100),
    'issue_date': _date(),
    'expiry_date': _date(),
    'remind_before_expiry': _boolean,
    'remind_days': _integer(minimum=0, maximum=3650, nullable=False),
}


def _form_fields():
    """Multipart form fields coerced to the JSON types the field parsers take."""
    data = {}
    for key, value in request.form.items():
        if key in ('remind_before_expiry',):
            data[key] = value.lower() in ('true', '1', 'on', 'yes')
        else:
            data[key] = value
    return data


@bp.route('/v1/documents', methods=['GET'])
@bp.route('/v1/vehicles/<int:vehicle_id>/documents', methods=['GET'])
@api_auth_required
def api_list_documents(vehicle_id=None):
    """List documents, newest first. Query parameters: vehicle_id, type, q (search)."""
    ids, error = _vehicle_filter(get_api_user(), vehicle_id)
    if error:
        return error
    query = Document.query.join(Vehicle).filter(Document.vehicle_id.in_(ids))
    if request.args.get('type'):
        query = query.filter(Document.document_type == request.args['type'])
    for term in (request.args.get('q') or '').split():
        like = f'%{term}%'
        query = query.filter(or_(Document.title.ilike(like), Document.description.ilike(like),
                                 Document.original_filename.ilike(like),
                                 Document.reference_number.ilike(like),
                                 Document.document_type.ilike(like), Vehicle.name.ilike(like)))
    rows, meta = _page(query.order_by(Document.created_at.desc(), Document.id.desc()))
    return jsonify({'documents': [_api_document(d) for d in rows], **meta})



@bp.route('/v1/vehicles/<int:vehicle_id>/documents', methods=['POST'])
@api_auth_required
def api_create_document(vehicle_id):
    """Upload a document as multipart/form-data.

    Required: file, title, document_type. Optional: description,
    reference_number, issue_date, expiry_date, remind_before_expiry, remind_days.
    """
    from app.routes.documents import ALLOWED_EXTENSIONS
    user = get_api_user()
    if _vehicle(vehicle_id, user) is None:
        return _not_found('Vehicle')
    data = _form_fields()
    document = Document(vehicle_id=vehicle_id, user_id=user.id, remind_before_expiry=True, remind_days=30)
    try:
        _apply(document, data, DOCUMENT_FIELDS, required=('title', 'document_type'))
    except ValueError as exc:
        return _api_error(str(exc))
    filename, error = _save_upload(request.files.get('file'), ALLOWED_EXTENSIONS, prefix='doc_')
    if error:
        return _api_error(error)
    original = secure_filename(request.files['file'].filename) or 'upload'
    document.filename = filename
    document.original_filename = original
    document.file_type = original.rsplit('.', 1)[1].lower() if '.' in original else None
    document.file_size = os.path.getsize(os.path.join(_upload_folder(), filename))
    db.session.add(document)
    db.session.commit()
    return jsonify(_api_document(document)), 201


@bp.route('/v1/documents/<int:document_id>', methods=['GET'])
@api_auth_required
def api_get_document(document_id):
    document = _record(Document, document_id, get_api_user())
    if document is None:
        return _not_found('Document')
    return jsonify(_api_document(document))


@bp.route('/v1/documents/<int:document_id>/download', methods=['GET'])
@api_auth_required
def api_download_document(document_id):
    """The stored file. ``?inline=true`` serves it for viewing rather than saving."""
    document = _record(Document, document_id, get_api_user())
    if document is None:
        return _not_found('Document')
    inline = request.args.get('inline', '').lower() in ('true', '1')
    return _send_upload(document.filename, document.original_filename, as_attachment=not inline)


@bp.route('/v1/documents/<int:document_id>', methods=['PUT', 'PATCH'])
@api_auth_required
def api_update_document(document_id):
    """Update a document's details (JSON). The file itself cannot be replaced."""
    document = _record(Document, document_id, get_api_user())
    if document is None:
        return _not_found('Document')
    data = _body()
    if data is None:
        return _no_body()
    try:
        _apply(document, data, DOCUMENT_FIELDS)
    except ValueError as exc:
        db.session.rollback()
        return _api_error(str(exc))
    db.session.commit()
    return jsonify(_api_document(document))


@bp.route('/v1/documents/<int:document_id>', methods=['DELETE'])
@api_auth_required
def api_delete_document(document_id):
    document = _record(Document, document_id, get_api_user())
    if document is None:
        return _not_found('Document')
    filename = document.filename
    db.session.delete(document)
    db.session.commit()
    _delete_file(filename)
    return jsonify({'success': True, 'message': 'Document deleted'})


# =============================================================================
# Receipts (fuel log and expense attachments) and vehicle photos
# =============================================================================

def _api_attachment(attachment):
    return {
        'id': attachment.id,
        'original_filename': attachment.original_filename,
        'file_type': attachment.file_type,
        'file_size': attachment.file_size,
        'description': attachment.description,
        'vehicle_id': attachment.vehicle_id,
        'fuel_log_id': attachment.fuel_log_id,
        'expense_id': attachment.expense_id,
        'download_url': url_for('api.api_download_attachment', attachment_id=attachment.id),
        'created_at': _iso(attachment.created_at),
    }


def _attachment_vehicle_id(attachment):
    if attachment.vehicle_id:
        return attachment.vehicle_id
    if attachment.fuel_log_id:
        return attachment.fuel_log.vehicle_id
    if attachment.expense_id:
        return attachment.expense.vehicle_id
    return None


def _new_attachment(file, allowed, **owner):
    filename, error = _save_upload(file, allowed)
    if error:
        return None, error
    original = file.filename
    attachment = Attachment(
        filename=filename, original_filename=original,
        file_type=original.rsplit('.', 1)[1].lower() if '.' in original else None,
        file_size=os.path.getsize(os.path.join(_upload_folder(), filename)),
        description=(request.form.get('description') or '').strip()[:200] or None, **owner)
    db.session.add(attachment)
    return attachment, None


@bp.route('/v1/attachments/<int:attachment_id>/download', methods=['GET'])
@api_auth_required
def api_download_attachment(attachment_id):
    """Download a receipt or photo. ``?inline=true`` serves it for viewing."""
    attachment = db.get_or_404(Attachment, attachment_id)
    if _attachment_vehicle_id(attachment) not in _visible_ids(get_api_user()):
        return _not_found('Attachment')
    inline = request.args.get('inline', '').lower() in ('true', '1')
    return _send_upload(attachment.filename, attachment.original_filename, as_attachment=not inline)


def _receipt_routes(kind, model, id_name, fk):
    label = 'Fuel log' if kind == 'fuel' else 'Expense'

    def list_view(**kwargs):
        row = _record(model, kwargs[id_name], get_api_user())
        if row is None:
            return _not_found(label)
        rows = row.attachments.order_by(Attachment.id).all()
        return jsonify({'attachments': [_api_attachment(a) for a in rows], 'count': len(rows)})

    def create_view(**kwargs):
        row = _record(model, kwargs[id_name], get_api_user())
        if row is None:
            return _not_found(label)
        attachment, error = _new_attachment(request.files.get('file'), RECEIPT_EXTENSIONS, **{fk: row.id})
        if error:
            return _api_error(error)
        db.session.commit()
        return jsonify(_api_attachment(attachment)), 201

    def delete_view(**kwargs):
        row = _record(model, kwargs[id_name], get_api_user())
        attachment = db.session.get(Attachment, kwargs['attachment_id'])
        if row is None or attachment is None or getattr(attachment, fk) != row.id:
            return _not_found('Attachment')
        filename = attachment.filename
        db.session.delete(attachment)
        db.session.commit()
        _delete_file(filename)
        return jsonify({'success': True, 'message': 'Attachment deleted'})

    base = f'/v1/{"fuel" if kind == "fuel" else "expenses"}/<int:{id_name}>/attachments'
    bp.add_url_rule(base, f'api_list_{kind}_attachments', api_auth_required(list_view), methods=['GET'])
    bp.add_url_rule(base, f'api_create_{kind}_attachment', api_auth_required(create_view), methods=['POST'])
    bp.add_url_rule(f'{base}/<int:attachment_id>', f'api_delete_{kind}_attachment',
                    api_auth_required(delete_view), methods=['DELETE'])


_receipt_routes('fuel', FuelLog, 'log_id', 'fuel_log_id')
_receipt_routes('expense', Expense, 'expense_id', 'expense_id')


def _photo_owner(vehicle, user):
    """Whether ``user`` may change this vehicle's photos (as on the web)."""
    return (user.can_write_vehicle(vehicle) if vehicle.garage_id
            else vehicle.owner_id == user.id or user.is_admin)


def _api_photo(photo, vehicle):
    data = _api_attachment(photo)
    data['is_primary'] = photo.filename == vehicle.image_filename
    return data


@bp.route('/v1/vehicles/<int:vehicle_id>/photos', methods=['GET'])
@api_auth_required
def api_list_vehicle_photos(vehicle_id):
    vehicle = _vehicle(vehicle_id, get_api_user())
    if vehicle is None:
        return _not_found('Vehicle')
    photos = vehicle.attachments.order_by(Attachment.id).all()
    return jsonify({'photos': [_api_photo(p, vehicle) for p in photos], 'count': len(photos)})


@bp.route('/v1/vehicles/<int:vehicle_id>/photos', methods=['POST'])
@api_auth_required
def api_add_vehicle_photo(vehicle_id):
    """Add a gallery photo (multipart field ``file``). The first becomes the main image."""
    user = get_api_user()
    vehicle = _vehicle(vehicle_id, user)
    if vehicle is None:
        return _not_found('Vehicle')
    if not _photo_owner(vehicle, user):
        return _api_error('Only the owner can change this vehicle\'s photos', 'forbidden', 403)
    photo, error = _new_attachment(request.files.get('file'), PHOTO_EXTENSIONS, vehicle_id=vehicle.id)
    if error:
        return _api_error(error)
    if not vehicle.image_filename:
        vehicle.image_filename = photo.filename
    db.session.commit()
    return jsonify(_api_photo(photo, vehicle)), 201


@bp.route('/v1/vehicles/<int:vehicle_id>/photos/<int:attachment_id>/primary', methods=['POST'])
@api_auth_required
def api_set_primary_vehicle_photo(vehicle_id, attachment_id):
    """Use a gallery photo as the vehicle's main image."""
    user = get_api_user()
    vehicle = _vehicle(vehicle_id, user)
    photo = db.session.get(Attachment, attachment_id)
    if vehicle is None or photo is None or photo.vehicle_id != vehicle_id:
        return _not_found('Photo')
    if not _photo_owner(vehicle, user):
        return _api_error('Only the owner can change this vehicle\'s photos', 'forbidden', 403)
    previous = vehicle.image_filename
    if previous and previous != photo.filename and not Attachment.query.filter_by(filename=previous).first():
        # Keep a main image uploaded through the vehicle form as a gallery photo.
        original = previous.split('_', 1)[1] if '_' in previous else previous
        path = os.path.join(_upload_folder(), previous)
        db.session.add(Attachment(
            filename=previous, original_filename=original,
            file_type=original.rsplit('.', 1)[1].lower() if '.' in original else None,
            file_size=os.path.getsize(path) if os.path.exists(path) else None, vehicle_id=vehicle.id))
    vehicle.image_filename = photo.filename
    db.session.commit()
    return jsonify(_api_photo(photo, vehicle))


@bp.route('/v1/vehicles/<int:vehicle_id>/photos/<int:attachment_id>', methods=['DELETE'])
@api_auth_required
def api_delete_vehicle_photo(vehicle_id, attachment_id):
    user = get_api_user()
    vehicle = _vehicle(vehicle_id, user)
    photo = db.session.get(Attachment, attachment_id)
    if vehicle is None or photo is None or photo.vehicle_id != vehicle_id:
        return _not_found('Photo')
    if not _photo_owner(vehicle, user):
        return _api_error('Only the owner can change this vehicle\'s photos', 'forbidden', 403)
    from app.routes.vehicles import _delete_unused_upload
    was_main = vehicle.image_filename == photo.filename
    filename = photo.filename
    db.session.delete(photo)
    db.session.flush()
    if was_main:
        remaining = vehicle.attachments.order_by(Attachment.id).first()
        vehicle.image_filename = remaining.filename if remaining else None
    db.session.commit()
    _delete_unused_upload(filename)
    return jsonify({'success': True, 'message': 'Photo deleted'})


# =============================================================================
# Vehicle sharing, archiving, statistics and timeline
# =============================================================================

def _vehicle_owner_error(vehicle, user):
    if vehicle.owner_id != user.id and not user.is_admin:
        return _api_error('Only the owner can do this', 'forbidden', 403)
    return None


@bp.route('/v1/vehicles/<int:vehicle_id>/archive', methods=['POST'])
@api_auth_required
def api_archive_vehicle(vehicle_id):
    user = get_api_user()
    vehicle = _vehicle(vehicle_id, user)
    if vehicle is None:
        return _not_found('Vehicle')
    error = _vehicle_owner_error(vehicle, user)
    if error:
        return error
    vehicle.is_active = False
    db.session.commit()
    return jsonify(_api_vehicle(vehicle))


@bp.route('/v1/vehicles/<int:vehicle_id>/unarchive', methods=['POST'])
@api_auth_required
def api_unarchive_vehicle(vehicle_id):
    user = get_api_user()
    vehicle = _vehicle(vehicle_id, user)
    if vehicle is None:
        return _not_found('Vehicle')
    error = _vehicle_owner_error(vehicle, user)
    if error:
        return error
    vehicle.is_active = True
    db.session.commit()
    return jsonify(_api_vehicle(vehicle))


def _api_user_ref(user):
    return {'id': user.id, 'username': user.username}


@bp.route('/v1/vehicles/<int:vehicle_id>/shares', methods=['GET'])
@api_auth_required
def api_list_vehicle_shares(vehicle_id):
    """Users a vehicle is shared with. Garage vehicles are shared through the garage."""
    user = get_api_user()
    vehicle = _vehicle(vehicle_id, user)
    if vehicle is None:
        return _not_found('Vehicle')
    error = _vehicle_owner_error(vehicle, user)
    if error:
        return error
    return jsonify({'shared_with': [_api_user_ref(u) for u in vehicle.shared_users.all()],
                    'is_shared': bool(vehicle.is_shared), 'garage_id': vehicle.garage_id})


@bp.route('/v1/vehicles/<int:vehicle_id>/shares', methods=['POST'])
@api_auth_required
def api_share_vehicle(vehicle_id):
    """Share a vehicle with another user. Required: username."""
    user = get_api_user()
    vehicle = _vehicle(vehicle_id, user)
    if vehicle is None:
        return _not_found('Vehicle')
    error = _vehicle_owner_error(vehicle, user)
    if error:
        return error
    if vehicle.garage_id:
        return _api_error('This vehicle is in a garage; manage access through the garage\'s members',
                          'conflict', 409)
    data = _body()
    if data is None:
        return _no_body()
    target = User.query.filter_by(username=data.get('username')).first() if data.get('username') else None
    if target is None:
        return _api_error('User not found', 'not_found', 404)
    if target.id == vehicle.owner_id:
        return _api_error('That user already owns this vehicle')
    if target in vehicle.shared_users.all():
        return _api_error('Vehicle already shared with this user', 'conflict', 409)
    vehicle.shared_users.append(target)
    db.session.commit()
    return jsonify({'shared_with': [_api_user_ref(u) for u in vehicle.shared_users.all()]}), 201


@bp.route('/v1/vehicles/<int:vehicle_id>/shares/<int:user_id>', methods=['DELETE'])
@api_auth_required
def api_unshare_vehicle(vehicle_id, user_id):
    user = get_api_user()
    vehicle = _vehicle(vehicle_id, user)
    if vehicle is None:
        return _not_found('Vehicle')
    error = _vehicle_owner_error(vehicle, user)
    if error:
        return error
    target = db.session.get(User, user_id)
    if target is None or target not in vehicle.shared_users.all():
        return _api_error('Vehicle is not shared with that user', 'not_found', 404)
    vehicle.shared_users.remove(target)
    db.session.commit()
    return jsonify({'success': True, 'message': 'Sharing removed'})


def _jsonable(value):
    """Turn statistics output into JSON values: dates as ISO strings, the
    period dataclass as an object, records through their ``to_dict``, and
    translated labels as text."""
    if dataclasses.is_dataclass(value) and not isinstance(value, type):
        data = {field.name: getattr(value, field.name) for field in dataclasses.fields(value)}
        if hasattr(value, 'days'):
            data['days'] = value.days
        return _jsonable(data)
    if hasattr(value, 'to_dict') and callable(value.to_dict):
        return _jsonable(value.to_dict())
    if isinstance(value, dict):
        return {str(k): _jsonable(v) for k, v in value.items()}
    if isinstance(value, (list, tuple, set)):
        return [_jsonable(v) for v in value]
    if isinstance(value, date):
        return value.isoformat()
    if value is None or isinstance(value, (bool, int, float, str)):
        return value
    return str(value)


@bp.route('/v1/vehicles/<int:vehicle_id>/statistics', methods=['GET'])
@api_auth_required
def api_vehicle_statistics(vehicle_id):
    """The statistics page's figures for a period.

    Query parameters are those of the web page: ``period`` (``all``, the
    default; ``12m``; ``ytd``; a year such as ``2025``; or ``custom`` with
    ISO ``from`` and ``to`` dates).
    """
    from app.vehicle_statistics import build_statistics
    user = get_api_user()
    vehicle = _vehicle(vehicle_id, user)
    if vehicle is None:
        return _not_found('Vehicle')
    return jsonify(_jsonable(build_statistics(vehicle, user, request.args)))


@bp.route('/v1/vehicles/<int:vehicle_id>/timeline', methods=['GET'])
@api_auth_required
def api_vehicle_timeline(vehicle_id):
    """Fuel, expense and charging events newest first, with monthly cost totals
    for the last 12 calendar months."""
    vehicle = _vehicle(vehicle_id, get_api_user())
    if vehicle is None:
        return _not_found('Vehicle')
    events = []
    for log in vehicle.fuel_logs.all():
        events.append({'date': _iso(log.date), 'type': 'fuel', 'id': log.id, 'title': log.station,
                       'cost': log.total_cost or 0, 'odometer': log.odometer, 'volume': log.volume,
                       'notes': log.notes, 'attachments': [_api_attachment(a) for a in log.attachments.all()]})
    for expense in vehicle.expenses.all():
        events.append({'date': _iso(expense.date), 'type': 'expense', 'id': expense.id,
                       'title': expense.description, 'category': expense.category,
                       'cost': expense.cost or 0, 'odometer': expense.odometer, 'notes': expense.notes,
                       'attachments': [_api_attachment(a) for a in expense.attachments.all()]})
    for charge in vehicle.charging_sessions.all():
        events.append({'date': _iso(charge.date), 'type': 'charging', 'id': charge.id,
                       'title': charge.location, 'cost': charge.total_cost or 0,
                       'odometer': charge.odometer, 'kwh_added': charge.kwh_added, 'notes': charge.notes,
                       'attachments': []})
    events.sort(key=lambda e: (e['date'] or '', e['odometer'] or 0), reverse=True)

    months = []
    today = date.today()
    year, month = today.year, today.month
    for _ in range(12):
        months.append((year, month))
        year, month = (year - 1, 12) if month == 1 else (year, month - 1)
    monthly = []
    for year, month in reversed(months):
        start = date(year, month, 1)
        end = date(year + 1, 1, 1) if month == 12 else date(year, month + 1, 1)

        def total(column, model):
            return round(db.session.query(func.sum(column)).filter(
                model.vehicle_id == vehicle.id, model.date >= start, model.date < end).scalar() or 0, 2)
        monthly.append({'month': start.strftime('%Y-%m'),
                        'fuel': total(FuelLog.total_cost, FuelLog),
                        'expenses': total(Expense.cost, Expense),
                        'charging': total(ChargingSession.total_cost, ChargingSession)})
    return jsonify({'events': events, 'count': len(events), 'monthly_costs': monthly})


# =============================================================================
# Fuel stations and prices
# =============================================================================

def _api_station(station):
    return {
        'id': station.id,
        'name': station.name,
        'brand': station.brand,
        'address': station.address,
        'city': station.city,
        'postcode': station.postcode,
        'latitude': station.latitude,
        'longitude': station.longitude,
        'notes': station.notes,
        'is_favorite': bool(station.is_favorite),
        'times_used': station.times_used or 0,
        'last_used': _iso(station.last_used),
        'price_source': station.price_source,
        'created_at': _iso(station.created_at),
    }


def _api_price(price, user):
    return {
        'id': price.id,
        'station_id': price.station_id,
        'station_name': price.station.name if price.station else None,
        'date': _iso(price.date),
        'fuel_type': price.fuel_type,
        'price_per_unit': price.price_per_unit,
        'fuel_log_id': price.fuel_log_id,
        'is_own': price.user_id == user.id,
    }


def _coordinate(limit):
    def parse(value, field):
        if value in (None, ''):
            return None
        if isinstance(value, bool) or not isinstance(value, (int, float, str)):
            raise ValueError(f'{field} must be a number')
        try:
            number = float(value)
        except ValueError:
            raise ValueError(f'{field} must be a number')
        if not -limit <= number <= limit:
            raise ValueError(f'{field} must be between -{limit} and {limit}')
        return number
    return parse


STATION_FIELDS = {
    'name': _text(100, required=True),
    'brand': _text(50),
    'address': _text(255),
    'city': _text(100),
    'postcode': _text(20),
    'latitude': _coordinate(90),
    'longitude': _coordinate(180),
    'notes': _text(),
    'is_favorite': _boolean,
}


@bp.route('/v1/stations', methods=['GET'])
@api_auth_required
def api_list_stations():
    """Fuel stations (shared across the instance), favourites and most used first."""
    stations = FuelStation.query.order_by(FuelStation.is_favorite.desc(), FuelStation.times_used.desc(),
                                          FuelStation.name).all()
    return jsonify({'stations': [_api_station(s) for s in stations], 'count': len(stations)})


@bp.route('/v1/stations', methods=['POST'])
@api_auth_required
def api_create_station():
    """Add a fuel station. Required: name."""
    data = _body()
    if data is None:
        return _no_body()
    station = FuelStation(user_id=get_api_user().id, is_favorite=False)
    try:
        _apply(station, data, STATION_FIELDS, required=('name',))
    except ValueError as exc:
        return _api_error(str(exc))
    db.session.add(station)
    db.session.commit()
    return jsonify(_api_station(station)), 201


@bp.route('/v1/stations/cheapest', methods=['GET'])
@api_auth_required
def api_cheapest_stations():
    """Each station's latest recorded price, cheapest first, grouped by fuel type."""
    user = get_api_user()
    latest = db.session.query(FuelPriceHistory.station_id,
                              func.max(FuelPriceHistory.date).label('max_date')
                              ).group_by(FuelPriceHistory.station_id).subquery()
    prices = db.session.query(FuelPriceHistory).join(latest, db.and_(
        FuelPriceHistory.station_id == latest.c.station_id,
        FuelPriceHistory.date == latest.c.max_date)).order_by(FuelPriceHistory.price_per_unit.asc()).all()
    grouped = {}
    for price in prices:
        grouped.setdefault(price.fuel_type, []).append(_api_price(price, user))
    return jsonify({'prices_by_fuel_type': grouped})


@bp.route('/v1/stations/<int:station_id>', methods=['GET'])
@api_auth_required
def api_get_station(station_id):
    return jsonify(_api_station(db.get_or_404(FuelStation, station_id)))


@bp.route('/v1/stations/<int:station_id>', methods=['PUT', 'PATCH'])
@api_auth_required
def api_update_station(station_id):
    station = db.get_or_404(FuelStation, station_id)
    data = _body()
    if data is None:
        return _no_body()
    try:
        _apply(station, data, STATION_FIELDS)
    except ValueError as exc:
        db.session.rollback()
        return _api_error(str(exc))
    db.session.commit()
    return jsonify(_api_station(station))


@bp.route('/v1/stations/<int:station_id>', methods=['DELETE'])
@api_auth_required
def api_delete_station(station_id):
    station = db.get_or_404(FuelStation, station_id)
    db.session.delete(station)
    db.session.commit()
    return jsonify({'success': True, 'message': 'Station deleted'})


@bp.route('/v1/stations/<int:station_id>/prices', methods=['GET'])
@api_auth_required
def api_station_prices(station_id):
    """A station's 50 most recent prices, and the key owner's own fill-up totals
    there, optionally for a ``date_from``/``date_to`` period."""
    user = get_api_user()
    station = db.get_or_404(FuelStation, station_id)
    try:
        period_from, period_to = _query_date('date_from'), _query_date('date_to')
    except ValueError as exc:
        return _api_error(str(exc))
    if period_from and period_to and period_from > period_to:
        period_from, period_to = period_to, period_from
    prices = FuelPriceHistory.query.filter_by(station_id=station.id).order_by(
        FuelPriceHistory.date.desc(), FuelPriceHistory.id.desc()).limit(50).all()

    logs = (FuelLog.query.join(FuelPriceHistory, FuelPriceHistory.fuel_log_id == FuelLog.id)
            .filter(FuelPriceHistory.station_id == station.id, FuelLog.vehicle_id.in_(_visible_ids(user))))
    if period_from:
        logs = logs.filter(FuelLog.date >= period_from)
    if period_to:
        logs = logs.filter(FuelLog.date <= period_to)
    logs = logs.distinct().all()
    volume = sum(log.volume or 0 for log in logs)
    spent = sum(log.total_cost or 0 for log in logs)
    by_fuel = {}
    for log in logs:
        group = by_fuel.setdefault(log.price_fuel_type, {'volume': 0, 'spent': 0})
        group['volume'] += log.volume or 0
        group['spent'] += log.total_cost or 0
    stats = {
        'count': len(logs), 'volume': volume, 'spent': spent,
        'average_price': spent / volume if volume else None,
        'first': _iso(min((log.date for log in logs), default=None)),
        'last': _iso(max((log.date for log in logs), default=None)),
        'by_fuel_type': [dict(fuel_type=fuel, **group,
                              average_price=group['spent'] / group['volume'] if group['volume'] else None)
                         for fuel, group in sorted(by_fuel.items())],
    }
    return jsonify({'station': _api_station(station), 'prices': [_api_price(p, user) for p in prices],
                    'my_fill_ups': stats})


@bp.route('/v1/station-prices/<int:price_id>', methods=['DELETE'])
@api_auth_required
def api_delete_station_price(price_id):
    """Delete a price entry you recorded."""
    price = db.get_or_404(FuelPriceHistory, price_id)
    if price.user_id != get_api_user().id:
        return _api_error('You can only delete your own price entries', 'forbidden', 403)
    db.session.delete(price)
    db.session.commit()
    return jsonify({'success': True, 'message': 'Price entry deleted'})


@bp.route('/v1/stations/uk-prices/refresh', methods=['POST'])
@bp.route('/v1/stations/<int:station_id>/uk-prices/refresh', methods=['POST'])
@api_auth_required
def api_refresh_uk_prices(station_id=None):
    """Pull live UK forecourt prices, for every station or one."""
    from app.services.uk_fuel_prices import UKFuelPriceService
    stations = [db.get_or_404(FuelStation, station_id)] if station_id else None
    if not UKFuelPriceService.is_enabled():
        return _api_error('UK fuel prices are not enabled. An admin can turn them on in Settings.',
                          'not_enabled', 400)
    return jsonify(_jsonable(UKFuelPriceService.refresh_prices(stations)))


# =============================================================================
# Trip templates and the trip report
# =============================================================================

TEMPLATE_FIELDS = {
    'name': _text(100, required=True),
    'purpose': _choice(TRIP_PURPOSES),
    'start_location': _text(200),
    'end_location': _text(200),
    'description': _text(200),
    'notes': _text(),
}


def _template(template_id, user):
    template = db.get_or_404(TripTemplate, template_id)
    return template if template.user_id == user.id else None


def _template_vehicle(data, template, user):
    if 'vehicle_id' not in data:
        return None
    vehicle_id = data['vehicle_id']
    if vehicle_id in (None, ''):
        template.vehicle_id = None
        return None
    if not isinstance(vehicle_id, int) or isinstance(vehicle_id, bool) or vehicle_id not in _visible_ids(user):
        return _not_found('Vehicle')
    template.vehicle_id = vehicle_id
    return None


@bp.route('/v1/trip-templates', methods=['GET'])
@api_auth_required
def api_list_trip_templates():
    """Your saved trip templates, by name."""
    templates = TripTemplate.query.filter_by(user_id=get_api_user().id).order_by(TripTemplate.name).all()
    return jsonify({'trip_templates': [t.to_dict() for t in templates], 'count': len(templates)})


@bp.route('/v1/trip-templates', methods=['POST'])
@api_auth_required
def api_create_trip_template():
    """Save a trip template. Required: name, purpose. Optional: vehicle_id."""
    user = get_api_user()
    data = _body()
    if data is None:
        return _no_body()
    template = TripTemplate(user_id=user.id)
    try:
        _apply(template, data, TEMPLATE_FIELDS, required=('name', 'purpose'))
    except ValueError as exc:
        return _api_error(str(exc))
    error = _template_vehicle(data, template, user)
    if error:
        return error
    db.session.add(template)
    db.session.commit()
    return jsonify(template.to_dict()), 201


@bp.route('/v1/trip-templates/<int:template_id>', methods=['GET'])
@api_auth_required
def api_get_trip_template(template_id):
    template = _template(template_id, get_api_user())
    if template is None:
        return _not_found('Trip template')
    return jsonify(template.to_dict())


@bp.route('/v1/trip-templates/<int:template_id>', methods=['PUT', 'PATCH'])
@api_auth_required
def api_update_trip_template(template_id):
    user = get_api_user()
    template = _template(template_id, user)
    if template is None:
        return _not_found('Trip template')
    data = _body()
    if data is None:
        return _no_body()
    try:
        _apply(template, data, TEMPLATE_FIELDS)
    except ValueError as exc:
        db.session.rollback()
        return _api_error(str(exc))
    error = _template_vehicle(data, template, user)
    if error:
        db.session.rollback()
        return error
    db.session.commit()
    return jsonify(template.to_dict())


@bp.route('/v1/trip-templates/<int:template_id>', methods=['DELETE'])
@api_auth_required
def api_delete_trip_template(template_id):
    template = _template(template_id, get_api_user())
    if template is None:
        return _not_found('Trip template')
    db.session.delete(template)
    db.session.commit()
    return jsonify({'success': True, 'message': 'Trip template deleted'})


@bp.route('/v1/trips/report', methods=['GET'])
@api_auth_required
def api_trip_report():
    """Distance by trip purpose for a year (default: this year), for tax returns.

    Query parameters: year, vehicle_id.
    """
    from app.utils import shared_reading_unit
    user = get_api_user()
    ids, error = _vehicle_filter(user)
    if error:
        return error
    year = request.args.get('year', type=int) or date.today().year
    trips = Trip.query.filter(Trip.vehicle_id.in_(ids), db.extract('year', Trip.date) == year).order_by(
        Trip.date.asc(), Trip.id.asc()).all()
    summary = {}
    for purpose, label in TRIP_PURPOSES:
        matching = [t for t in trips if t.purpose == purpose]
        summary[purpose] = {'label': str(label), 'count': len(matching),
                            'distance': sum(t.distance for t in matching)}
    years = sorted({int(y[0]) for y in db.session.query(db.extract('year', Trip.date)).filter(
        Trip.vehicle_id.in_(ids)).distinct().all() if y[0]}, reverse=True)
    unit = (shared_reading_unit([t.vehicle for t in trips], user.distance_unit)
            if trips else user.distance_unit)
    return jsonify({
        'year': year,
        'available_years': years,
        'summary': summary,
        'total_distance': sum(t.distance for t in trips),
        'business_distance': summary['business']['distance'],
        # None when the trips' vehicles meter differently (km, miles, hours).
        'distance_unit': unit,
        'trips': [t.to_dict() for t in trips],
    })


# =============================================================================
# Garages
# =============================================================================

def _api_garage(garage, user, detail=False):
    data = {
        'id': garage.id,
        'name': garage.name,
        'owner': _api_user_ref(garage.owner) if garage.owner else None,
        'role': garage.role_for(user),
        'vehicle_count': garage.vehicles.count(),
        'created_at': _iso(garage.created_at),
    }
    if detail:
        data['vehicles'] = [_api_vehicle(v) for v in garage.vehicles.order_by(Vehicle.name).all()]
        data['members'] = ([dict(_api_user_ref(m.user), role=m.role) for m in garage.members]
                           if garage.can_manage(user) else [])
    return data


def _garage(garage_id, user, manage=False):
    """(garage, error) for a garage the user can see, or manage when asked."""
    garage = db.get_or_404(Garage, garage_id)
    if not garage.can_access(user):
        return None, _not_found('Garage')
    if manage and not (garage.can_manage(user) and user.can_write('vehicles')):
        return None, _api_error('Only the garage owner can do this', 'forbidden', 403)
    return garage, None


def _garage_name(data):
    name = data.get('name')
    name = name.strip() if isinstance(name, str) else ''
    if not name or len(name) > 100:
        raise ValueError('name is required and must be at most 100 characters')
    return name


@bp.route('/v1/garages', methods=['GET'])
@api_auth_required
def api_list_garages():
    user = get_api_user()
    garages = user.get_garages()
    return jsonify({'garages': [_api_garage(g, user) for g in garages], 'count': len(garages)})


@bp.route('/v1/garages', methods=['POST'])
@api_auth_required
def api_create_garage():
    """Create a garage you own. Required: name."""
    user = get_api_user()
    data = _body()
    if data is None:
        return _no_body()
    try:
        name = _garage_name(data)
    except ValueError as exc:
        return _api_error(str(exc))
    garage = Garage(owner_id=user.id, name=name)
    db.session.add(garage)
    db.session.commit()
    return jsonify(_api_garage(garage, user, detail=True)), 201


@bp.route('/v1/garages/<int:garage_id>', methods=['GET'])
@api_auth_required
def api_get_garage(garage_id):
    user = get_api_user()
    garage, error = _garage(garage_id, user)
    if error:
        return error
    return jsonify(_api_garage(garage, user, detail=True))


@bp.route('/v1/garages/<int:garage_id>', methods=['PUT', 'PATCH'])
@api_auth_required
def api_update_garage(garage_id):
    """Rename a garage (``name``) or hand it to another user (``owner_username``).

    A new owner must be an editor or administrator; the previous owner stays
    on as an editor.
    """
    user = get_api_user()
    garage, error = _garage(garage_id, user, manage=True)
    if error:
        return error
    data = _body()
    if data is None:
        return _no_body()
    if 'name' in data:
        try:
            garage.name = _garage_name(data)
        except ValueError as exc:
            return _api_error(str(exc))
    if 'owner_username' in data:
        new_owner = User.query.filter_by(username=data['owner_username']).first() \
            if isinstance(data['owner_username'], str) else None
        if new_owner is None or not new_owner.has_full_write_access:
            db.session.rollback()
            return _api_error('owner_username must name an editor or administrator')
        if new_owner.id != garage.owner_id:
            if db.session.get(GarageMember, (garage.id, garage.owner_id)) is None:
                db.session.add(GarageMember(garage_id=garage.id, user_id=garage.owner_id, role='editor'))
            incoming = db.session.get(GarageMember, (garage.id, new_owner.id))
            if incoming:
                db.session.delete(incoming)
            garage.owner_id = new_owner.id
    db.session.commit()
    db.session.refresh(garage)
    return jsonify(_api_garage(garage, user, detail=True))


@bp.route('/v1/garages/<int:garage_id>', methods=['DELETE'])
@api_auth_required
def api_delete_garage(garage_id):
    """Delete an empty garage."""
    garage, error = _garage(garage_id, get_api_user(), manage=True)
    if error:
        return error
    if garage.vehicles.count():
        return _api_error('Move vehicles out before deleting this garage', 'conflict', 409)
    db.session.delete(garage)
    db.session.commit()
    return jsonify({'success': True, 'message': 'Garage deleted'})


@bp.route('/v1/garages/<int:garage_id>/members', methods=['PUT'])
@api_auth_required
def api_set_garage_member(garage_id):
    """Add a member or change their role. Required: username, role (viewer or editor)."""
    user = get_api_user()
    garage, error = _garage(garage_id, user, manage=True)
    if error:
        return error
    data = _body()
    if data is None:
        return _no_body()
    member = User.query.filter_by(username=data.get('username')).first() \
        if isinstance(data.get('username'), str) else None
    if member is None:
        return _api_error('User not found', 'not_found', 404)
    if member.id == garage.owner_id:
        return _api_error('The owner is not a member')
    if data.get('role') not in ('viewer', 'editor'):
        return _api_error('role must be one of: viewer, editor')
    existing = db.session.get(GarageMember, (garage.id, member.id))
    if existing:
        existing.role = data['role']
    else:
        db.session.add(GarageMember(garage_id=garage.id, user_id=member.id, role=data['role']))
    db.session.commit()
    db.session.refresh(garage)
    return jsonify(_api_garage(garage, user, detail=True))


@bp.route('/v1/garages/<int:garage_id>/members/<int:user_id>', methods=['DELETE'])
@api_auth_required
def api_remove_garage_member(garage_id, user_id):
    user = get_api_user()
    garage, error = _garage(garage_id, user, manage=True)
    if error:
        return error
    existing = db.session.get(GarageMember, (garage.id, user_id))
    if existing is None:
        return _api_error('That user is not a member', 'not_found', 404)
    db.session.delete(existing)
    db.session.commit()
    return jsonify({'success': True, 'message': 'Member removed'})


def _movable(vehicle, user):
    """Whether ``user`` may move ``vehicle`` between garages (as on the web)."""
    if not (vehicle.owner_id == user.id or user.is_admin
            or (vehicle.garage and vehicle.garage.can_manage(user))):
        return False
    return not vehicle.garage or vehicle.garage.can_manage(user)


@bp.route('/v1/garages/<int:garage_id>/vehicles', methods=['POST'])
@api_auth_required
def api_add_garage_vehicle(garage_id):
    """Move a vehicle into a garage. Required: vehicle_id."""
    user = get_api_user()
    garage, error = _garage(garage_id, user, manage=True)
    if error:
        return error
    data = _body()
    if data is None:
        return _no_body()
    vehicle_id = data.get('vehicle_id')
    vehicle = (db.session.get(Vehicle, vehicle_id)
               if isinstance(vehicle_id, int) and not isinstance(vehicle_id, bool) else None)
    if vehicle is None or vehicle.id not in _visible_ids(user):
        return _not_found('Vehicle')
    if not _movable(vehicle, user):
        return _api_error('You cannot move this vehicle', 'forbidden', 403)
    vehicle.garage = garage
    db.session.commit()
    return jsonify(_api_garage(garage, user, detail=True))


@bp.route('/v1/garages/<int:garage_id>/vehicles/<int:vehicle_id>', methods=['DELETE'])
@api_auth_required
def api_remove_garage_vehicle(garage_id, vehicle_id):
    """Take a vehicle out of a garage; it returns to its owner's own vehicles."""
    user = get_api_user()
    garage, error = _garage(garage_id, user, manage=True)
    if error:
        return error
    vehicle = db.session.get(Vehicle, vehicle_id)
    if vehicle is None or vehicle.garage_id != garage.id:
        return _not_found('Vehicle')
    if not _movable(vehicle, user):
        return _api_error('You cannot move this vehicle', 'forbidden', 403)
    vehicle.garage = None
    db.session.commit()
    return jsonify({'success': True, 'message': 'Vehicle removed from garage'})


# =============================================================================
# Dashboard and search
# =============================================================================

@bp.route('/v1/dashboard', methods=['GET'])
@api_auth_required
def api_dashboard():
    """Fleet totals, spending by category and month, recent activity and what is due.

    Query parameters: vehicle_id, or garage_id (a garage id or ``ungrouped``).
    """
    from app.utils import shared_reading_unit
    user = get_api_user()
    vehicles = user.get_all_vehicles()
    garage = request.args.get('garage_id')
    if garage == 'ungrouped':
        vehicles = [v for v in vehicles if v.garage_id is None]
    elif garage:
        vehicles = [v for v in vehicles if str(v.garage_id) == garage]
    ids, error = _vehicle_filter(user)
    if error:
        return error
    vehicles = [v for v in vehicles if v.id in ids]
    ids = [v.id for v in vehicles]

    def total(column, model):
        return (db.session.query(func.sum(column)).filter(model.vehicle_id.in_(ids)).scalar() or 0) if ids else 0

    fuel_cost = total(FuelLog.total_cost, FuelLog)
    expense_cost = total(Expense.cost, Expense)
    charging_cost = total(ChargingSession.total_cost, ChargingSession)
    allowance = total(MileageAllowance.amount, MileageAllowance)
    distance = sum(v.get_total_distance(user.distance_unit) for v in vehicles)
    cost = fuel_cost + expense_cost + charging_cost
    unit = shared_reading_unit(vehicles, user.distance_unit) if vehicles else user.distance_unit

    by_category = {}
    if ids:
        for category, amount in db.session.query(Expense.category, func.sum(Expense.cost)).filter(
                Expense.vehicle_id.in_(ids)).group_by(Expense.category).all():
            if amount:
                by_category[category] = round(amount, 2)
    if fuel_cost:
        by_category['fuel'] = round(fuel_cost, 2)
    if charging_cost:
        by_category['charging'] = round(charging_cost, 2)

    monthly = []
    today = date.today()
    for back in range(5, -1, -1):
        month, year = today.month - back, today.year
        while month <= 0:
            month, year = month + 12, year - 1
        start = date(year, month, 1)
        end = date(year + 1, 1, 1) if month == 12 else date(year, month + 1, 1)

        def in_month(column, model):
            return round((db.session.query(func.sum(column)).filter(
                model.vehicle_id.in_(ids), model.date >= start, model.date < end).scalar() or 0), 2) if ids else 0
        monthly.append({'month': start.strftime('%Y-%m'), 'fuel': in_month(FuelLog.total_cost, FuelLog),
                        'expenses': in_month(Expense.cost, Expense),
                        'charging': in_month(ChargingSession.total_cost, ChargingSession)})

    horizon = today + timedelta(days=30)
    reminders = Reminder.query.filter(
        Reminder.vehicle_id.in_(ids), or_(Reminder.is_completed.is_(False), Reminder.is_completed.is_(None)),
        Reminder.due_date <= horizon).order_by(Reminder.due_date).all() if ids else []
    schedules = MaintenanceSchedule.query.filter(
        MaintenanceSchedule.vehicle_id.in_(ids), MaintenanceSchedule.is_active.is_(True)).all() if ids else []
    odometers = {v.id: v.get_last_odometer() for v in vehicles}
    due = [s for s in schedules if s.is_due(odometers.get(s.vehicle_id)) or s.is_due_soon(odometers.get(s.vehicle_id))]

    return jsonify({
        'vehicle_count': len(vehicles),
        'totals': {
            'fuel_cost': round(fuel_cost, 2), 'expense_cost': round(expense_cost, 2),
            'charging_cost': round(charging_cost, 2), 'total_cost': round(cost, 2),
            'allowance': round(allowance, 2), 'net_cost': round(cost - allowance, 2),
            'distance': round(distance, 2),
            # None when the vehicles meter differently (km, miles, hours).
            'distance_unit': unit,
            'cost_per_distance': round(cost / distance, 4) if distance > 0 and unit else None,
            'net_cost_per_distance': round((cost - allowance) / distance, 4) if distance > 0 and unit else None,
        },
        'currency': user.currency,
        'spending_by_category': by_category,
        'category_labels': {value: str(label) for value, label in EXPENSE_CATEGORIES},
        'monthly_spending': monthly,
        'recent_fuel_logs': [log.to_dict(user.consumption_unit, user.volume_unit) for log in (
            FuelLog.query.filter(FuelLog.vehicle_id.in_(ids)).order_by(
                FuelLog.date.desc(), FuelLog.odometer.desc()).limit(5).all() if ids else [])],
        'recent_expenses': [e.to_dict() for e in (
            Expense.query.filter(Expense.vehicle_id.in_(ids)).order_by(
                Expense.date.desc(), Expense.id.desc()).limit(5).all() if ids else [])],
        'reminders_due': [_api_reminder(r) for r in reminders],
        'maintenance_due': [_api_schedule(s, odometers.get(s.vehicle_id)) for s in due],
    })


@bp.route('/v1/search', methods=['GET'])
@api_auth_required
def api_search():
    """Search expenses, fuel logs, documents, notes, trips and charging sessions.

    Query parameters: q, date_from, date_to (at least one), vehicle_id.
    Up to 50 results of each kind, newest first.
    """
    user = get_api_user()
    q = (request.args.get('q') or '').strip()
    try:
        date_from, date_to = _query_date('date_from'), _query_date('date_to')
    except ValueError as exc:
        return _api_error(str(exc))
    if not (q or date_from or date_to):
        return _api_error('q, date_from or date_to is required')
    ids, error = _vehicle_filter(user)
    if error:
        return error
    like = f'%{q}%'

    def search(model, columns, date_column, order):
        query = model.query.filter(model.vehicle_id.in_(ids))
        if q:
            query = query.filter(or_(*[column.ilike(like) for column in columns]))
        if date_from:
            query = query.filter(date_column >= date_from)
        if date_to:
            query = query.filter(date_column <= date_to)
        return query.order_by(order.desc()).limit(SEARCH_LIMIT).all()

    results = {
        'expenses': [e.to_dict() for e in search(
            Expense, (Expense.description, Expense.vendor, Expense.notes, Expense.category),
            Expense.date, Expense.date)],
        'fuel_logs': [f.to_dict(user.consumption_unit, user.volume_unit) for f in search(
            FuelLog, (FuelLog.station, FuelLog.notes), FuelLog.date, FuelLog.date)],
        'documents': [_api_document(d) for d in search(
            Document, (Document.title, Document.description, Document.original_filename),
            Document.issue_date, Document.created_at)],
        'notes': [n.to_dict() for n in search(Note, (Note.title, Note.content), Note.date, Note.date)],
        'trips': [t.to_dict() for t in search(
            Trip, (Trip.description, Trip.start_location, Trip.end_location, Trip.notes), Trip.date, Trip.date)],
        'charging': [c.to_dict() for c in search(
            ChargingSession, (ChargingSession.location, ChargingSession.notes),
            ChargingSession.date, ChargingSession.date)],
    }
    return jsonify({'query': q, 'date_from': _iso(date_from), 'date_to': _iso(date_to),
                    'results': results, 'total': sum(len(v) for v in results.values()),
                    'limit_per_type': SEARCH_LIMIT})


# =============================================================================
# The key owner's account and preferences
# =============================================================================

def _api_me(user):
    return {
        'id': user.id,
        'username': user.username,
        'email': user.email,
        'is_admin': bool(user.is_admin),
        'role': user.effective_role,
        'preferences': {
            'language': user.language,
            'distance_unit': user.distance_unit,
            'volume_unit': user.volume_unit,
            'consumption_unit': user.consumption_unit,
            'tread_unit': user.tread_unit,
            'currency': user.currency,
            'date_format': user.date_format,
            'thousand_separator': user.thousand_separator,
            'round_costs': bool(user.round_costs),
            'show_net_cost_per_distance': bool(user.show_net_cost_per_distance),
            'dark_mode': bool(user.dark_mode),
            'start_page': user.start_page,
            'default_vehicle_id': user.default_vehicle_id,
            'show_quick_entry': bool(user.show_quick_entry),
            'menu': {name: bool(getattr(user, f'show_menu_{name}')) for name in MENU_FIELDS},
        },
        'notifications': {
            'email_reminders': bool(user.email_reminders),
            'reminder_days_before': user.reminder_days_before,
            'notification_method': user.notification_method,
            'webhook_url': user.webhook_url,
            'ntfy_topic': user.ntfy_topic,
            # The token itself is never returned, as on the settings page (#90).
            'ntfy_token_set': bool(user.ntfy_token),
            'pushover_user_key': user.pushover_user_key,
        },
        'created_at': _iso(user.created_at),
    }


def _currency(value, field):
    if not isinstance(value, str) or not value.strip() or len(value.strip()) > 10:
        raise ValueError(f'{field} must be a currency code or symbol of at most 10 characters')
    return value.strip()


def _webhook(value, field):
    from app.security import validate_webhook_url
    if value in (None, ''):
        return None
    if not isinstance(value, str):
        raise ValueError(f'{field} must be a string')
    valid, error = validate_webhook_url(value)
    if not valid:
        raise ValueError(f'Invalid {field}: {error}')
    return value


def _default_vehicle(user):
    def parse(value, field):
        if value in (None, ''):
            return None
        if not isinstance(value, int) or isinstance(value, bool) or value not in _visible_ids(user):
            raise ValueError(f'{field} must be the id of a vehicle you can access')
        return value
    return parse


def _preference_fields(user):
    from app import LANGUAGES, DATE_FORMATS
    return {
        'language': _choice(list(LANGUAGES)),
        'distance_unit': _choice(['km', 'mi']),
        'volume_unit': _choice(['L', 'gal', 'us_gal']),
        'consumption_unit': _choice(['L/100km', 'km/L', 'mpg', 'mpg_us']),
        'tread_unit': _choice(list(TREAD_UNITS)),
        'currency': _currency,
        'date_format': _choice(list(DATE_FORMATS)),
        'thousand_separator': _choice(['none', 'space', 'comma', 'period']),
        'round_costs': _boolean,
        'show_net_cost_per_distance': _boolean,
        'dark_mode': _boolean,
        'start_page': _choice(START_PAGES),
        'default_vehicle_id': _default_vehicle(user),
        'show_quick_entry': _boolean,
    }


NOTIFICATION_FIELDS = {
    'email_reminders': _boolean,
    'reminder_days_before': _integer(minimum=0, maximum=365, nullable=False),
    'notification_method': _choice(NOTIFICATION_METHODS),
    'webhook_url': _webhook,
    'ntfy_topic': _text(200),
    'ntfy_token': _text(200),
    'pushover_user_key': _text(50),
}


@bp.route('/v1/me', methods=['GET'])
@api_auth_required
def api_get_me():
    """The account the API key belongs to, with its preferences."""
    return jsonify(_api_me(get_api_user()))


@bp.route('/v1/me', methods=['PATCH', 'PUT'])
@api_auth_required
def api_update_me():
    """Change your preferences, notification settings and menu.

    Send any of ``preferences``, ``notifications`` and ``preferences.menu``
    as objects of the fields to change. Email address and password can only
    be changed in the web interface, so a leaked key cannot take over the
    account.
    """
    user = get_api_user()
    data = _body()
    if data is None:
        return _no_body()
    preferences = data.get('preferences', {})
    notifications = data.get('notifications', {})
    if not isinstance(preferences, dict) or not isinstance(notifications, dict):
        return _api_error('preferences and notifications must be objects')
    menu = preferences.get('menu', {})
    if not isinstance(menu, dict):
        return _api_error('preferences.menu must be an object')
    try:
        _apply(user, {k: v for k, v in preferences.items() if k != 'menu'}, _preference_fields(user))
        _apply(user, notifications, NOTIFICATION_FIELDS)
        for name, value in menu.items():
            if name not in MENU_FIELDS:
                raise ValueError('preferences.menu keys must be: ' + ', '.join(MENU_FIELDS))
            setattr(user, f'show_menu_{name}', _boolean(value, f'menu.{name}'))
    except ValueError as exc:
        db.session.rollback()
        return _api_error(str(exc))
    db.session.commit()
    return jsonify(_api_me(user))


# =============================================================================
# User administration (administrators only)
# =============================================================================

def _api_user(user):
    return {
        'id': user.id,
        'username': user.username,
        'email': user.email,
        'is_admin': bool(user.is_admin),
        'role': user.role if user.role in ROLE_WRITE_SCOPES else ROLE_EDITOR,
        'effective_role': user.effective_role,
        'has_api_key': bool(user.api_key),
        'created_at': _iso(user.created_at),
    }


def _admin_only(user):
    if not user.is_admin:
        return _api_error('Administrator access required', 'forbidden', 403)
    return None


def _email(value, field):
    import re
    if not isinstance(value, str) or not re.fullmatch(r'[^@\s<>]+@[^@\s<>]+\.[^@\s<>]+', value.strip()):
        raise ValueError(f'{field} must be an email address')
    return value.strip()


@bp.route('/v1/users', methods=['GET'])
@api_auth_required
def api_list_users():
    user = get_api_user()
    error = _admin_only(user)
    if error:
        return error
    users = User.query.order_by(User.username).all()
    return jsonify({'users': [_api_user(u) for u in users], 'count': len(users)})


@bp.route('/v1/users', methods=['POST'])
@api_auth_required
def api_create_user():
    """Create an account. Required: username, email, password. Optional: role, is_admin."""
    from app.security import validate_password_strength
    error = _admin_only(get_api_user())
    if error:
        return error
    data = _body()
    if data is None:
        return _no_body()
    try:
        username = _text(64, required=True)(data.get('username'), 'username')
        email = _email(data.get('email'), 'email')
        role = _choice(list(ROLE_WRITE_SCOPES))(data.get('role', ROLE_EDITOR), 'role')
        is_admin = _boolean(data.get('is_admin', False), 'is_admin')
    except ValueError as exc:
        return _api_error(str(exc))
    password = data.get('password')
    valid, message = validate_password_strength(password) if isinstance(password, str) else (False, 'password is required')
    if not valid:
        return _api_error(message)
    if User.query.filter_by(username=username).first():
        return _api_error('Username already exists', 'conflict', 409)
    if User.query.filter_by(email=email).first():
        return _api_error('Email already in use', 'conflict', 409)
    user = User(username=username, email=email, is_admin=is_admin, role=role)
    user.set_password(password)
    db.session.add(user)
    db.session.commit()
    return jsonify(_api_user(user)), 201


@bp.route('/v1/users/<int:user_id>', methods=['GET'])
@api_auth_required
def api_get_user(user_id):
    error = _admin_only(get_api_user())
    if error:
        return error
    return jsonify(_api_user(db.get_or_404(User, user_id)))


@bp.route('/v1/users/<int:user_id>', methods=['PUT', 'PATCH'])
@api_auth_required
def api_update_user(user_id):
    """Change an account's email, password, role or administrator status.

    You cannot change your own administrator status, and the last
    administrator cannot be demoted.
    """
    from app.security import validate_password_strength
    acting = get_api_user()
    error = _admin_only(acting)
    if error:
        return error
    user = db.get_or_404(User, user_id)
    data = _body()
    if data is None:
        return _no_body()
    try:
        if 'email' in data:
            email = _email(data['email'], 'email')
            if User.query.filter(User.email == email, User.id != user.id).first():
                return _api_error('Email already in use by another account', 'conflict', 409)
            user.email = email
        if 'role' in data:
            user.role = _choice(list(ROLE_WRITE_SCOPES))(data['role'], 'role')
        if 'is_admin' in data:
            is_admin = _boolean(data['is_admin'], 'is_admin')
            if user.id == acting.id and not is_admin:
                raise ValueError('You cannot remove your own administrator status')
            if user.is_admin and not is_admin and User.query.filter_by(is_admin=True).count() <= 1:
                raise ValueError('Cannot remove admin status from the last administrator')
            user.is_admin = is_admin
        if 'password' in data:
            valid, message = (validate_password_strength(data['password'])
                              if isinstance(data['password'], str) else (False, 'password must be a string'))
            if not valid:
                raise ValueError(message)
            user.set_password(data['password'])
    except ValueError as exc:
        db.session.rollback()
        return _api_error(str(exc))
    db.session.commit()
    return jsonify(_api_user(user))


@bp.route('/v1/users/<int:user_id>', methods=['DELETE'])
@api_auth_required
def api_delete_user(user_id):
    acting = get_api_user()
    error = _admin_only(acting)
    if error:
        return error
    user = db.get_or_404(User, user_id)
    if user.id == acting.id:
        return _api_error('You cannot delete your own account')
    if Garage.query.filter_by(owner_id=user.id).first():
        return _api_error('Transfer garage ownership before deleting this account', 'conflict', 409)
    db.session.delete(user)
    db.session.commit()
    return jsonify({'success': True, 'message': 'User deleted'})
