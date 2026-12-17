"""Tests for the REST API v1 endpoints that cover the rest of the web interface.

Reminders, maintenance, recurring expenses, notes, allowances, odometer
readings, parts, documents, receipts, photos, stations, trip templates,
garages, sharing, statistics, the dashboard, search, account preferences and
user administration.
"""
import io
from datetime import date, timedelta

import pytest

from app import db
from app.models import (
    Attachment, Document, Expense, FuelPriceHistory, FuelStation, Garage, GarageMember,
    MaintenanceEvent, MaintenanceSchedule, MileageAllowance, Note, OdometerReading,
    Reminder, Trip, TripTemplate, User, Vehicle, VehiclePart, ROLE_CONTRIBUTOR, ROLE_VIEWER,
)

PNG = b'\x89PNG\r\n\x1a\n' + b'\x00' * 64


def _key(username, role=None, is_admin=False, share_with=None):
    user = User(username=username, email=f'{username}@example.com', role=role, is_admin=is_admin)
    user.set_password('TestPass123!')
    db.session.add(user)
    db.session.commit()
    if share_with is not None:
        share_with.shared_users.append(user)
    key = user.generate_api_key()
    db.session.commit()
    return user, {'X-API-Key': key}


@pytest.fixture
def other_vehicle(app, admin_user):
    vehicle = Vehicle(owner_id=admin_user.id, name='Not yours', vehicle_type='car')
    db.session.add(vehicle)
    db.session.commit()
    return vehicle


@pytest.fixture
def admin_headers(admin_user):
    key = admin_user.generate_api_key()
    db.session.commit()
    return {'X-API-Key': key}


# ---------------------------------------------------------------------------
# Reference data and vehicles
# ---------------------------------------------------------------------------

class TestVocabularies:
    @pytest.mark.parametrize('path,key', [
        ('reminder-types', 'reminder_types'), ('maintenance-types', 'maintenance_types'),
        ('document-types', 'document_types'), ('part-types', 'part_types'),
        ('recurring-frequencies', 'frequencies'), ('fuel-types', 'fuel_types'),
        ('vehicle-types', 'vehicle_types'), ('spec-types', 'spec_types'),
    ])
    def test_lists_values_and_labels(self, client, api_headers, path, key):
        resp = client.get(f'/api/v1/{path}', headers=api_headers)
        assert resp.status_code == 200
        values = resp.get_json()[key]
        assert values and {'id', 'name'} <= set(values[0])

    def test_requires_key(self, client):
        assert client.get('/api/v1/part-types').status_code == 401


class TestVehicleFields:
    def test_create_with_full_fields(self, client, api_headers):
        resp = client.post('/api/v1/vehicles', headers=api_headers, json={
            'name': 'Tractor', 'vehicle_type': 'tractor', 'tracking_unit': 'hours',
            'starting_odometer': 120, 'notes': 'Farm', 'custodian': 'Sam',
            'annual_mileage_limit': 500, 'annual_mileage_start_date': '2026-01-01',
            'default_trip_purpose': 'personal',
            'specs': [{'spec_type': 'oil_type', 'value': '15W-40'},
                      {'spec_type': 'custom', 'label': 'Hitch', 'value': 'Cat 2'}],
        })
        assert resp.status_code == 201, resp.get_json()
        data = resp.get_json()
        assert data['tracking_unit'] == 'hours'
        assert data['starting_odometer'] == 120
        assert data['default_trip_purpose'] == 'personal'
        assert data['annual_mileage_start_date'] == '2026-01-01'
        assert [s['value'] for s in data['specs']] == ['15W-40', 'Cat 2']
        assert data['specs'][1]['label'] == 'Hitch'

    def test_tracking_unit_locked_once_readings_exist(self, client, api_headers, sample_fuel_log,
                                                      sample_vehicle):
        resp = client.patch(f'/api/v1/vehicles/{sample_vehicle.id}', headers=api_headers,
                            json={'tracking_unit': 'hours'})
        assert resp.status_code == 409
        assert db.session.get(Vehicle, sample_vehicle.id).tracking_unit in (None, 'mileage')

    def test_bad_field_rejected(self, client, api_headers, sample_vehicle):
        resp = client.patch(f'/api/v1/vehicles/{sample_vehicle.id}', headers=api_headers,
                            json={'default_trip_purpose': 'holiday'})
        assert resp.status_code == 400

    def test_list_filters_archived(self, client, api_headers, sample_vehicle, test_user):
        archived = Vehicle(owner_id=test_user.id, name='Old', vehicle_type='car', is_active=False)
        db.session.add(archived)
        db.session.commit()
        names = [v['name'] for v in client.get('/api/v1/vehicles?active=true',
                                                 headers=api_headers).get_json()['vehicles']]
        assert names == ['Test Car']

    def test_archive_and_unarchive(self, client, api_headers, sample_vehicle):
        resp = client.post(f'/api/v1/vehicles/{sample_vehicle.id}/archive', headers=api_headers)
        assert resp.status_code == 200 and resp.get_json()['is_active'] is False
        resp = client.post(f'/api/v1/vehicles/{sample_vehicle.id}/unarchive', headers=api_headers)
        assert resp.get_json()['is_active'] is True

    def test_archive_needs_owner(self, client, sample_vehicle):
        _user, headers = _key('sharer', share_with=sample_vehicle)
        resp = client.post(f'/api/v1/vehicles/{sample_vehicle.id}/archive', headers=headers)
        assert resp.status_code == 403

    def test_share_and_unshare(self, client, api_headers, sample_vehicle, admin_user):
        resp = client.post(f'/api/v1/vehicles/{sample_vehicle.id}/shares', headers=api_headers,
                           json={'username': 'admin'})
        assert resp.status_code == 201
        assert [u['username'] for u in resp.get_json()['shared_with']] == ['admin']
        again = client.post(f'/api/v1/vehicles/{sample_vehicle.id}/shares', headers=api_headers,
                            json={'username': 'admin'})
        assert again.status_code == 409
        resp = client.delete(f'/api/v1/vehicles/{sample_vehicle.id}/shares/{admin_user.id}',
                             headers=api_headers)
        assert resp.status_code == 200
        assert sample_vehicle.shared_users.count() == 0

    def test_statistics_and_timeline(self, client, api_headers, sample_vehicle, sample_fuel_log,
                                     sample_expense):
        stats = client.get(f'/api/v1/vehicles/{sample_vehicle.id}/statistics', headers=api_headers)
        assert stats.status_code == 200
        period = stats.get_json()['period']
        assert period['key'] == 'all' and period['days'] >= 1
        biggest = stats.get_json()['costs']['biggest_expenses']
        assert biggest and biggest[0]['id'] == sample_expense.id
        assert client.get(f'/api/v1/vehicles/{sample_vehicle.id}/statistics?period=ytd',
                          headers=api_headers).get_json()['period']['key'] == 'ytd'
        timeline = client.get(f'/api/v1/vehicles/{sample_vehicle.id}/timeline', headers=api_headers)
        data = timeline.get_json()
        assert {e['type'] for e in data['events']} == {'fuel', 'expense'}
        assert len(data['monthly_costs']) == 12

    def test_other_users_vehicle_hidden(self, client, api_headers, other_vehicle):
        for path in ('statistics', 'timeline', 'reminders', 'notes', 'parts', 'photos',
                     'odometer-readings', 'maintenance/history'):
            resp = client.get(f'/api/v1/vehicles/{other_vehicle.id}/{path}', headers=api_headers)
            assert resp.status_code == 404, path


# ---------------------------------------------------------------------------
# Reminders
# ---------------------------------------------------------------------------

class TestReminders:
    def test_create_list_update_delete(self, client, api_headers, sample_vehicle):
        url = f'/api/v1/vehicles/{sample_vehicle.id}/reminders'
        resp = client.post(url, headers=api_headers, json={
            'title': 'MOT', 'reminder_type': 'mot', 'due_date': '2027-03-01',
            'recurrence': 'yearly', 'recurrence_interval': 1})
        assert resp.status_code == 201, resp.get_json()
        reminder_id = resp.get_json()['id']

        listed = client.get('/api/v1/reminders', headers=api_headers).get_json()
        assert [r['id'] for r in listed['reminders']] == [reminder_id]
        assert client.get(url, headers=api_headers).get_json()['total'] == 1

        resp = client.patch(f'/api/v1/reminders/{reminder_id}', headers=api_headers,
                            json={'title': 'MOT test', 'notify_days_before': 14})
        assert resp.get_json()['title'] == 'MOT test'
        assert resp.get_json()['notify_days_before'] == 14

        assert client.delete(f'/api/v1/reminders/{reminder_id}', headers=api_headers).status_code == 200
        assert db.session.get(Reminder, reminder_id) is None

    def test_validation(self, client, api_headers, sample_vehicle):
        url = f'/api/v1/vehicles/{sample_vehicle.id}/reminders'
        assert client.post(url, headers=api_headers, json={
            'title': 'x', 'reminder_type': 'nope', 'due_date': '2027-01-01'}).status_code == 400
        assert client.post(url, headers=api_headers, json={
            'title': 'x', 'reminder_type': 'mot', 'due_date': 'tomorrow'}).status_code == 400
        assert client.post(url, headers=api_headers, json={'title': 'x'}).status_code == 400

    def test_complete_recurring_creates_next(self, client, api_headers, sample_vehicle, test_user):
        reminder = Reminder(vehicle_id=sample_vehicle.id, user_id=test_user.id, title='Tax',
                            reminder_type='tax', due_date=date(2027, 1, 1), recurrence='yearly',
                            recurrence_interval=1)
        db.session.add(reminder)
        db.session.commit()
        resp = client.post(f'/api/v1/reminders/{reminder.id}/complete', headers=api_headers)
        data = resp.get_json()
        assert data['reminder']['is_completed'] is True
        assert data['next_reminder']['due_date'] == '2028-01-01'

        resp = client.post(f'/api/v1/reminders/{reminder.id}/uncomplete', headers=api_headers)
        assert resp.get_json()['is_completed'] is False

    def test_other_users_reminder_hidden(self, client, api_headers, other_vehicle, admin_user):
        reminder = Reminder(vehicle_id=other_vehicle.id, user_id=admin_user.id, title='Secret',
                            reminder_type='custom', due_date=date(2027, 1, 1))
        db.session.add(reminder)
        db.session.commit()
        assert client.get(f'/api/v1/reminders/{reminder.id}', headers=api_headers).status_code == 404
        assert client.delete(f'/api/v1/reminders/{reminder.id}', headers=api_headers).status_code == 404

    def test_contributor_cannot_write(self, client, sample_vehicle):
        _user, headers = _key('contrib', ROLE_CONTRIBUTOR, share_with=sample_vehicle)
        resp = client.post(f'/api/v1/vehicles/{sample_vehicle.id}/reminders', headers=headers, json={
            'title': 'x', 'reminder_type': 'mot', 'due_date': '2027-01-01'})
        assert resp.status_code == 403
        assert resp.get_json()['code'] == 'permission_denied'
        assert client.get('/api/v1/reminders', headers=headers).status_code == 200


# ---------------------------------------------------------------------------
# Maintenance
# ---------------------------------------------------------------------------

class TestMaintenance:
    def test_create_calculates_next_due(self, client, api_headers, sample_vehicle):
        resp = client.post(f'/api/v1/vehicles/{sample_vehicle.id}/maintenance', headers=api_headers, json={
            'name': 'Oil', 'maintenance_type': 'oil_change', 'interval_km': 10000, 'interval_months': 12,
            'last_performed_date': '2026-01-15', 'last_performed_odometer': 20000})
        assert resp.status_code == 201, resp.get_json()
        data = resp.get_json()
        assert data['next_due_date'] == '2027-01-15'
        assert data['next_due_odometer'] == 30000
        assert MaintenanceEvent.query.filter_by(schedule_id=data['id']).count() == 1

    def test_complete_creates_expense_and_history(self, client, api_headers, sample_vehicle, test_user):
        schedule = MaintenanceSchedule(vehicle_id=sample_vehicle.id, user_id=test_user.id, name='Service',
                                       maintenance_type='full_service', interval_months=12,
                                       estimated_cost=200)
        db.session.add(schedule)
        db.session.commit()
        resp = client.post(f'/api/v1/maintenance/{schedule.id}/complete', headers=api_headers, json={
            'performed_date': '2026-06-01', 'odometer': 15000, 'create_expense': True, 'vendor': 'Garage'})
        assert resp.status_code == 200, resp.get_json()
        data = resp.get_json()
        assert data['schedule']['last_performed_date'] == '2026-06-01'
        assert data['schedule']['next_due_date'] == '2027-06-01'
        assert data['expense']['category'] == 'service'
        assert data['expense']['cost'] == 200

        history = client.get(f'/api/v1/vehicles/{sample_vehicle.id}/maintenance/history',
                             headers=api_headers).get_json()
        assert any(e['source'] == 'schedule' and e['performed_date'] == '2026-06-01' for e in history['events'])
        detail = client.get(f'/api/v1/maintenance/{schedule.id}', headers=api_headers).get_json()
        assert detail['history'][0]['performed_date'] == '2026-06-01'

    def test_list_update_delete(self, client, api_headers, sample_vehicle, test_user):
        schedule = MaintenanceSchedule(vehicle_id=sample_vehicle.id, user_id=test_user.id, name='Tyres',
                                       maintenance_type='tire_rotation')
        db.session.add(schedule)
        db.session.commit()
        listed = client.get(f'/api/v1/vehicles/{sample_vehicle.id}/maintenance', headers=api_headers)
        assert [s['name'] for s in listed.get_json()['schedules']] == ['Tyres']
        resp = client.patch(f'/api/v1/maintenance/{schedule.id}', headers=api_headers,
                            json={'interval_months': 6, 'next_due_date': '2027-02-02'})
        assert resp.get_json()['next_due_date'] == '2027-02-02'
        assert client.patch(f'/api/v1/maintenance/{schedule.id}', headers=api_headers,
                            json={'maintenance_type': 'bogus'}).status_code == 400
        assert client.delete(f'/api/v1/maintenance/{schedule.id}', headers=api_headers).status_code == 200


# ---------------------------------------------------------------------------
# Recurring expenses
# ---------------------------------------------------------------------------

class TestRecurring:
    def test_create_generate_pause(self, client, api_headers, sample_vehicle):
        start = date.today().replace(day=1)
        resp = client.post(f'/api/v1/vehicles/{sample_vehicle.id}/recurring-expenses', headers=api_headers,
                           json={'name': 'Insurance', 'category': 'insurance', 'frequency': 'monthly',
                                 'amount': 45.5, 'start_date': start.isoformat()})
        assert resp.status_code == 201, resp.get_json()
        recurring = resp.get_json()
        assert recurring['next_due'] == start.isoformat()

        resp = client.post(f'/api/v1/recurring-expenses/{recurring["id"]}/generate', headers=api_headers)
        assert resp.status_code == 201, resp.get_json()
        assert resp.get_json()['expense']['cost'] == 45.5
        assert resp.get_json()['expense']['date'] == start.isoformat()
        nxt = resp.get_json()['recurring_expense']['next_due']
        assert nxt > start.isoformat()
        again = client.post(f'/api/v1/recurring-expenses/{recurring["id"]}/generate', headers=api_headers)
        assert again.get_json()['expense']['date'] == nxt
        assert Expense.query.count() == 2

        resp = client.patch(f'/api/v1/recurring-expenses/{recurring["id"]}', headers=api_headers,
                            json={'is_active': False})
        assert resp.get_json()['is_active'] is False
        assert client.get('/api/v1/recurring-expenses', headers=api_headers).get_json()['count'] == 1
        assert client.delete(f'/api/v1/recurring-expenses/{recurring["id"]}',
                             headers=api_headers).status_code == 200

    def test_bad_frequency(self, client, api_headers, sample_vehicle):
        resp = client.post(f'/api/v1/vehicles/{sample_vehicle.id}/recurring-expenses', headers=api_headers,
                           json={'name': 'x', 'category': 'tax', 'frequency': 'hourly',
                                 'start_date': '2026-01-01'})
        assert resp.status_code == 400


# ---------------------------------------------------------------------------
# Notes, allowances, odometer readings, parts
# ---------------------------------------------------------------------------

class TestNotesAndAllowances:
    def test_note_crud(self, client, api_headers, sample_vehicle):
        resp = client.post(f'/api/v1/vehicles/{sample_vehicle.id}/notes', headers=api_headers,
                           json={'title': 'Noise', 'content': 'Rattle from the boot', 'odometer': 1234})
        assert resp.status_code == 201
        note = resp.get_json()
        assert note['date'] == date.today().isoformat()
        assert client.get('/api/v1/notes', headers=api_headers).get_json()['total'] == 1
        resp = client.patch(f'/api/v1/notes/{note["id"]}', headers=api_headers, json={'content': 'Fixed'})
        assert resp.get_json()['content'] == 'Fixed'
        assert client.patch(f'/api/v1/notes/{note["id"]}', headers=api_headers,
                            json={'content': ''}).status_code == 400
        assert client.delete(f'/api/v1/notes/{note["id"]}', headers=api_headers).status_code == 200
        assert Note.query.count() == 0

    def test_note_requires_content(self, client, api_headers, sample_vehicle):
        resp = client.post(f'/api/v1/vehicles/{sample_vehicle.id}/notes', headers=api_headers,
                           json={'title': 'Empty'})
        assert resp.status_code == 400

    def test_allowance_crud_and_date_filter(self, client, api_headers, sample_vehicle):
        url = f'/api/v1/vehicles/{sample_vehicle.id}/allowances'
        resp = client.post(url, headers=api_headers, json={
            'date': '2026-03-01', 'distance': 100, 'rate_per_unit': 0.45, 'amount': 45})
        assert resp.status_code == 201
        allowance_id = resp.get_json()['id']
        client.post(url, headers=api_headers, json={'date': '2025-03-01', 'amount': 10})
        listed = client.get(url + '?date_from=2026-01-01', headers=api_headers).get_json()
        assert [a['id'] for a in listed['allowances']] == [allowance_id]
        assert client.post(url, headers=api_headers, json={'amount': -5}).status_code == 400
        assert client.delete(f'/api/v1/allowances/{allowance_id}', headers=api_headers).status_code == 200
        assert MileageAllowance.query.count() == 1


class TestOdometerReadings:
    def test_create_list_delete(self, client, api_headers, sample_vehicle):
        url = f'/api/v1/vehicles/{sample_vehicle.id}/odometer-readings'
        resp = client.post(url, headers=api_headers, json={'date': '2026-05-01', 'reading': 15000})
        assert resp.status_code == 201
        reading_id = resp.get_json()['id']
        data = client.get(url, headers=api_headers).get_json()
        assert data['count'] == 1 and data['history']['readings'] == [15000]
        assert client.delete(f'/api/v1/odometer-readings/{reading_id}', headers=api_headers).status_code == 200
        assert OdometerReading.query.count() == 0

    def test_future_date_rejected(self, client, api_headers, sample_vehicle):
        future = (date.today() + timedelta(days=3)).isoformat()
        resp = client.post(f'/api/v1/vehicles/{sample_vehicle.id}/odometer-readings', headers=api_headers,
                           json={'date': future, 'reading': 1})
        assert resp.status_code == 400


class TestParts:
    def test_part_crud(self, client, api_headers, sample_vehicle):
        resp = client.post(f'/api/v1/vehicles/{sample_vehicle.id}/parts', headers=api_headers,
                           json={'name': 'Oil', 'part_type': 'oil', 'specification': '5W-30', 'quantity': 4.5,
                                 'unit': 'L'})
        assert resp.status_code == 201
        part_id = resp.get_json()['id']
        assert client.get(f'/api/v1/vehicles/{sample_vehicle.id}/parts',
                          headers=api_headers).get_json()['count'] == 1
        resp = client.put(f'/api/v1/parts/{part_id}', headers=api_headers, json={'part_number': 'X-1'})
        assert resp.get_json()['part_number'] == 'X-1'
        assert client.post(f'/api/v1/vehicles/{sample_vehicle.id}/parts', headers=api_headers,
                           json={'name': 'Oil', 'part_type': 'gearbox'}).status_code == 400
        assert client.delete(f'/api/v1/parts/{part_id}', headers=api_headers).status_code == 200
        assert VehiclePart.query.count() == 0

    def test_viewer_cannot_write(self, client, sample_vehicle):
        _user, headers = _key('viewer', ROLE_VIEWER, share_with=sample_vehicle)
        resp = client.post(f'/api/v1/vehicles/{sample_vehicle.id}/parts', headers=headers,
                           json={'name': 'Oil', 'part_type': 'oil'})
        assert resp.status_code == 403


# ---------------------------------------------------------------------------
# Documents, receipts and photos
# ---------------------------------------------------------------------------

class TestDocuments:
    def test_upload_download_update_delete(self, client, api_headers, sample_vehicle):
        resp = client.post(f'/api/v1/vehicles/{sample_vehicle.id}/documents', headers=api_headers,
                           data={'title': 'Policy', 'document_type': 'insurance', 'expiry_date': '2027-01-01',
                                 'file': (io.BytesIO(b'policy text'), 'policy.txt')},
                           content_type='multipart/form-data')
        assert resp.status_code == 201, resp.get_json()
        document = resp.get_json()
        assert document['file_type'] == 'txt' and document['expiry_date'] == '2027-01-01'

        download = client.get(document['download_url'], headers=api_headers)
        assert download.status_code == 200 and download.data == b'policy text'

        found = client.get('/api/v1/documents?q=policy', headers=api_headers).get_json()
        assert found['total'] == 1

        resp = client.patch(f'/api/v1/documents/{document["id"]}', headers=api_headers,
                            json={'reference_number': 'ABC123', 'expiry_date': None})
        assert resp.get_json()['reference_number'] == 'ABC123'
        assert resp.get_json()['expiry_date'] is None

        stored = db.session.get(Document, document['id']).filename
        assert client.delete(f'/api/v1/documents/{document["id"]}', headers=api_headers).status_code == 200
        import os
        assert not os.path.exists(os.path.join('/tmp/may_test_uploads', stored))

    def test_rejects_missing_or_bad_file(self, client, api_headers, sample_vehicle):
        url = f'/api/v1/vehicles/{sample_vehicle.id}/documents'
        assert client.post(url, headers=api_headers, data={'title': 'x', 'document_type': 'other'},
                           content_type='multipart/form-data').status_code == 400
        assert client.post(url, headers=api_headers,
                           data={'title': 'x', 'document_type': 'other',
                                 'file': (io.BytesIO(b'MZ'), 'virus.exe')},
                           content_type='multipart/form-data').status_code == 400

    def test_other_users_document_hidden(self, client, api_headers, other_vehicle, admin_user):
        document = Document(vehicle_id=other_vehicle.id, user_id=admin_user.id, title='Secret',
                            document_type='other', filename='x.txt', original_filename='x.txt')
        db.session.add(document)
        db.session.commit()
        assert client.get(f'/api/v1/documents/{document.id}/download', headers=api_headers).status_code == 404


class TestAttachments:
    def test_expense_receipt(self, client, api_headers, sample_expense):
        url = f'/api/v1/expenses/{sample_expense.id}/attachments'
        resp = client.post(url, headers=api_headers, data={'file': (io.BytesIO(PNG), 'receipt.png')},
                           content_type='multipart/form-data')
        assert resp.status_code == 201, resp.get_json()
        attachment = resp.get_json()
        assert client.get(url, headers=api_headers).get_json()['count'] == 1
        assert client.get(attachment['download_url'], headers=api_headers).data == PNG
        assert client.delete(f'{url}/{attachment["id"]}', headers=api_headers).status_code == 200
        assert Attachment.query.count() == 0

    def test_fuel_receipt_content_checked(self, client, api_headers, sample_fuel_log):
        resp = client.post(f'/api/v1/fuel/{sample_fuel_log.id}/attachments', headers=api_headers,
                           data={'file': (io.BytesIO(b'not really a png at all'), 'receipt.png')},
                           content_type='multipart/form-data')
        assert resp.status_code == 400

    def test_vehicle_photos(self, client, api_headers, sample_vehicle):
        url = f'/api/v1/vehicles/{sample_vehicle.id}/photos'
        first = client.post(url, headers=api_headers, data={'file': (io.BytesIO(PNG), 'a.png')},
                            content_type='multipart/form-data').get_json()
        second = client.post(url, headers=api_headers, data={'file': (io.BytesIO(PNG), 'b.png')},
                             content_type='multipart/form-data').get_json()
        assert first['is_primary'] is True and second['is_primary'] is False
        resp = client.post(f'{url}/{second["id"]}/primary', headers=api_headers)
        assert resp.get_json()['is_primary'] is True
        assert client.delete(f'{url}/{second["id"]}', headers=api_headers).status_code == 200
        photos = client.get(url, headers=api_headers).get_json()['photos']
        assert [p['id'] for p in photos] == [first['id']] and photos[0]['is_primary']


# ---------------------------------------------------------------------------
# Stations and trip templates
# ---------------------------------------------------------------------------

class TestStations:
    def test_station_crud_and_prices(self, client, api_headers, test_user, sample_fuel_log):
        resp = client.post('/api/v1/stations', headers=api_headers,
                           json={'name': 'Shell Main St', 'brand': 'Shell', 'latitude': 51.5})
        assert resp.status_code == 201
        station_id = resp.get_json()['id']
        price = FuelPriceHistory(station_id=station_id, user_id=test_user.id, date=date(2026, 1, 1),
                                 fuel_type='petrol', price_per_unit=1.45, fuel_log_id=sample_fuel_log.id)
        db.session.add(price)
        db.session.commit()

        data = client.get(f'/api/v1/stations/{station_id}/prices', headers=api_headers).get_json()
        assert data['prices'][0]['price_per_unit'] == 1.45
        assert data['my_fill_ups']['count'] == 1
        cheapest = client.get('/api/v1/stations/cheapest', headers=api_headers).get_json()
        assert cheapest['prices_by_fuel_type']['petrol'][0]['station_id'] == station_id

        assert client.patch(f'/api/v1/stations/{station_id}', headers=api_headers,
                            json={'latitude': 123}).status_code == 400
        resp = client.patch(f'/api/v1/stations/{station_id}', headers=api_headers, json={'is_favorite': True})
        assert resp.get_json()['is_favorite'] is True

        assert client.delete(f'/api/v1/station-prices/{price.id}', headers=api_headers).status_code == 200
        assert client.delete(f'/api/v1/stations/{station_id}', headers=api_headers).status_code == 200
        assert FuelStation.query.count() == 0

    def test_cannot_delete_others_price(self, client, api_headers, admin_user):
        station = FuelStation(user_id=admin_user.id, name='Esso')
        db.session.add(station)
        db.session.flush()
        price = FuelPriceHistory(station_id=station.id, user_id=admin_user.id, date=date(2026, 1, 1),
                                 fuel_type='diesel', price_per_unit=1.5)
        db.session.add(price)
        db.session.commit()
        assert client.delete(f'/api/v1/station-prices/{price.id}', headers=api_headers).status_code == 403


class TestTripTemplatesAndReport:
    def test_template_crud(self, client, api_headers, sample_vehicle, other_vehicle):
        resp = client.post('/api/v1/trip-templates', headers=api_headers, json={
            'name': 'Office', 'purpose': 'business', 'start_location': 'Home', 'end_location': 'Work',
            'vehicle_id': sample_vehicle.id})
        assert resp.status_code == 201
        template_id = resp.get_json()['id']
        assert resp.get_json()['vehicle_id'] == sample_vehicle.id
        assert client.patch(f'/api/v1/trip-templates/{template_id}', headers=api_headers,
                            json={'vehicle_id': other_vehicle.id}).status_code == 404
        assert client.get('/api/v1/trip-templates', headers=api_headers).get_json()['count'] == 1
        assert client.delete(f'/api/v1/trip-templates/{template_id}', headers=api_headers).status_code == 200
        assert TripTemplate.query.count() == 0

    def test_templates_are_private(self, client, api_headers, admin_user):
        template = TripTemplate(user_id=admin_user.id, name='Mine', purpose='personal')
        db.session.add(template)
        db.session.commit()
        assert client.get(f'/api/v1/trip-templates/{template.id}', headers=api_headers).status_code == 404

    def test_report(self, client, api_headers, sample_vehicle, test_user):
        db.session.add_all([
            Trip(vehicle_id=sample_vehicle.id, user_id=test_user.id, date=date(2026, 2, 1),
                 start_odometer=100, end_odometer=150, purpose='business'),
            Trip(vehicle_id=sample_vehicle.id, user_id=test_user.id, date=date(2026, 3, 1),
                 start_odometer=150, end_odometer=160, purpose='personal'),
        ])
        db.session.commit()
        data = client.get('/api/v1/trips/report?year=2026', headers=api_headers).get_json()
        assert data['business_distance'] == 50
        assert data['total_distance'] == 60
        assert data['available_years'] == [2026]


# ---------------------------------------------------------------------------
# Garages
# ---------------------------------------------------------------------------

class TestGarages:
    def test_garage_lifecycle(self, client, api_headers, sample_vehicle, admin_user):
        resp = client.post('/api/v1/garages', headers=api_headers, json={'name': 'Family'})
        assert resp.status_code == 201
        garage_id = resp.get_json()['id']

        resp = client.post(f'/api/v1/garages/{garage_id}/vehicles', headers=api_headers,
                           json={'vehicle_id': sample_vehicle.id})
        assert [v['id'] for v in resp.get_json()['vehicles']] == [sample_vehicle.id]

        resp = client.put(f'/api/v1/garages/{garage_id}/members', headers=api_headers,
                          json={'username': 'admin', 'role': 'viewer'})
        assert resp.get_json()['members'] == [{'id': admin_user.id, 'username': 'admin', 'role': 'viewer'}]

        assert client.delete(f'/api/v1/garages/{garage_id}', headers=api_headers).status_code == 409
        resp = client.patch(f'/api/v1/garages/{garage_id}', headers=api_headers, json={'name': 'Renamed'})
        assert resp.get_json()['name'] == 'Renamed'

        assert client.delete(f'/api/v1/garages/{garage_id}/members/{admin_user.id}',
                             headers=api_headers).status_code == 200
        assert client.delete(f'/api/v1/garages/{garage_id}/vehicles/{sample_vehicle.id}',
                             headers=api_headers).status_code == 200
        assert client.delete(f'/api/v1/garages/{garage_id}', headers=api_headers).status_code == 200
        assert Garage.query.count() == 0

    def test_garage_viewer_cannot_change_garage_vehicle(self, client, api_headers, sample_vehicle, test_user):
        garage = Garage(owner_id=test_user.id, name='Fleet')
        db.session.add(garage)
        db.session.flush()
        sample_vehicle.garage_id = garage.id
        viewer, headers = _key('gviewer')
        db.session.add(GarageMember(garage_id=garage.id, user_id=viewer.id, role='viewer'))
        db.session.commit()

        assert client.get(f'/api/v1/garages/{garage.id}', headers=headers).get_json()['role'] == 'viewer'
        resp = client.post(f'/api/v1/vehicles/{sample_vehicle.id}/notes', headers=headers,
                           json={'content': 'should fail'})
        assert resp.status_code == 403
        assert client.patch(f'/api/v1/garages/{garage.id}', headers=headers,
                            json={'name': 'Mine now'}).status_code == 403
        assert Note.query.count() == 0

    def test_create_vehicle_in_garage(self, client, api_headers, test_user):
        garage = Garage(owner_id=test_user.id, name='Fleet')
        db.session.add(garage)
        db.session.commit()
        resp = client.post('/api/v1/vehicles', headers=api_headers,
                           json={'name': 'Van', 'vehicle_type': 'van', 'garage_id': garage.id})
        assert resp.status_code == 201 and resp.get_json()['garage_id'] == garage.id


# ---------------------------------------------------------------------------
# Dashboard, search, account and users
# ---------------------------------------------------------------------------

class TestDashboardAndSearch:
    def test_dashboard(self, client, api_headers, sample_vehicle, sample_fuel_log, sample_expense, test_user):
        db.session.add(Reminder(vehicle_id=sample_vehicle.id, user_id=test_user.id, title='Soon',
                                reminder_type='custom', due_date=date.today() + timedelta(days=3)))
        db.session.commit()
        data = client.get('/api/v1/dashboard', headers=api_headers).get_json()
        assert data['vehicle_count'] == 1
        assert data['totals']['total_cost'] > 0
        assert len(data['monthly_spending']) == 6
        assert [r['title'] for r in data['reminders_due']] == ['Soon']
        assert data['recent_expenses'][0]['id'] == sample_expense.id

    def test_search(self, client, api_headers, sample_vehicle, test_user, other_vehicle, admin_user):
        db.session.add_all([
            Note(vehicle_id=sample_vehicle.id, user_id=test_user.id, date=date(2026, 1, 1),
                 content='Squeaky brakes'),
            Note(vehicle_id=other_vehicle.id, user_id=admin_user.id, date=date(2026, 1, 1),
                 content='Squeaky door'),
        ])
        db.session.commit()
        data = client.get('/api/v1/search?q=squeaky', headers=api_headers).get_json()
        assert [n['content'] for n in data['results']['notes']] == ['Squeaky brakes']
        assert client.get('/api/v1/search', headers=api_headers).status_code == 400


class TestMe:
    def test_read_and_update_preferences(self, client, api_headers):
        data = client.get('/api/v1/me', headers=api_headers).get_json()
        assert data['username'] == 'testuser' and data['preferences']['currency'] == 'GBP'
        resp = client.patch('/api/v1/me', headers=api_headers, json={
            'preferences': {'volume_unit': 'gal', 'menu': {'tires': False}},
            'notifications': {'notification_method': 'ntfy', 'ntfy_token': 'secret'}})
        assert resp.status_code == 200, resp.get_json()
        data = resp.get_json()
        assert data['preferences']['volume_unit'] == 'gal'
        assert data['preferences']['menu']['tires'] is False
        assert data['notifications']['ntfy_token_set'] is True
        assert 'secret' not in resp.get_data(as_text=True)

    def test_rejects_bad_values_and_unsafe_webhooks(self, client, api_headers):
        assert client.patch('/api/v1/me', headers=api_headers,
                            json={'preferences': {'distance_unit': 'furlongs'}}).status_code == 400
        assert client.patch('/api/v1/me', headers=api_headers,
                            json={'notifications': {'webhook_url': 'http://127.0.0.1/hook'}}).status_code == 400

    def test_cannot_change_email_or_password(self, client, api_headers, test_user):
        client.patch('/api/v1/me', headers=api_headers,
                     json={'email': 'evil@example.com', 'password': 'Whatever123!'})
        assert db.session.get(User, test_user.id).email == 'test@example.com'

    def test_viewer_can_update_own_preferences(self, client):
        _user, headers = _key('readonly', ROLE_VIEWER)
        resp = client.patch('/api/v1/me', headers=headers, json={'preferences': {'dark_mode': True}})
        assert resp.status_code == 200


class TestUsers:
    def test_admin_manages_users(self, client, admin_headers):
        resp = client.post('/api/v1/users', headers=admin_headers, json={
            'username': 'newbie', 'email': 'newbie@example.com', 'password': 'StrongPass123!',
            'role': 'contributor'})
        assert resp.status_code == 201, resp.get_json()
        user_id = resp.get_json()['id']
        assert client.post('/api/v1/users', headers=admin_headers, json={
            'username': 'newbie', 'email': 'x@example.com', 'password': 'StrongPass123!'}).status_code == 409
        resp = client.patch(f'/api/v1/users/{user_id}', headers=admin_headers, json={'role': 'viewer'})
        assert resp.get_json()['role'] == 'viewer'
        assert any(u['username'] == 'newbie'
                   for u in client.get('/api/v1/users', headers=admin_headers).get_json()['users'])
        assert client.delete(f'/api/v1/users/{user_id}', headers=admin_headers).status_code == 200

    def test_last_admin_protected(self, client, admin_headers, admin_user):
        resp = client.patch(f'/api/v1/users/{admin_user.id}', headers=admin_headers, json={'is_admin': False})
        assert resp.status_code == 400
        assert client.delete(f'/api/v1/users/{admin_user.id}', headers=admin_headers).status_code == 400

    def test_non_admin_refused(self, client, api_headers):
        assert client.get('/api/v1/users', headers=api_headers).status_code == 403
        assert client.post('/api/v1/users', headers=api_headers, json={
            'username': 'x', 'email': 'x@example.com', 'password': 'StrongPass123!'}).status_code == 403
