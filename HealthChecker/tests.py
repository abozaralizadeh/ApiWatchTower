"""
This file demonstrates writing tests using the unittest module. These will pass
when you run "manage.py test".

Replace this with more appropriate tests for your application.
"""

from datetime import timedelta
from unittest.mock import MagicMock, patch

import django
from django.contrib import admin
from django.contrib.auth.models import User
from django.core.exceptions import ValidationError
from django.test import RequestFactory, TestCase

from .admin import HealthCheckRuleAdmin, duplicate_all
from .models import Header, HealthCheckRecord, HealthCheckRule, parse_temporary_headers
from .tasks import make_http_call

# TODO: Configure your database in settings.py and sync before running tests.


class SimpleTest(TestCase):
    """Tests for the application views."""

    # Django requires an explicit setup() when running tests in PTVS
    @classmethod
    def setUpClass(cls):
        super(SimpleTest, cls).setUpClass()
        django.setup()

    def test_basic_addition(self):
        """
        Tests that 1 + 1 always equals 2.
        """
        self.assertEqual(1 + 1, 2)


class TemporaryHeadersTest(TestCase):
    """Regression tests for temporary (non-persisted) per-rule HTTP headers."""

    def test_parse_temporary_headers_empty_values(self):
        self.assertEqual(parse_temporary_headers(None), {})
        self.assertEqual(parse_temporary_headers(''), {})
        self.assertEqual(parse_temporary_headers('   \n\t  '), {})

    def test_parse_temporary_headers_json_object(self):
        raw = '{"X-Source-IP": "10.0.0.1", "X-Source-Port": 8080, "X-Empty": null}'
        self.assertEqual(
            parse_temporary_headers(raw),
            {'X-Source-IP': '10.0.0.1', 'X-Source-Port': '8080', 'X-Empty': ''},
        )

    def test_parse_temporary_headers_key_value_lines(self):
        raw = 'X-Source-IP: 10.0.0.1\n\nOrigin: https://example.com:8443\nX-Blank:'
        self.assertEqual(
            parse_temporary_headers(raw),
            {'X-Source-IP': '10.0.0.1', 'Origin': 'https://example.com:8443', 'X-Blank': ''},
        )

    def test_parse_temporary_headers_invalid_inputs_raise(self):
        for bad in ('{"broken": ', '[1, 2]', 'MissingColon', ': empty-key', '{"": "val"}'):
            with self.subTest(bad=bad):
                with self.assertRaises(ValueError):
                    parse_temporary_headers(bad)

        rule = HealthCheckRule(
            name='Bad Rule',
            url='https://example.com/health',
            temporary_headers='InvalidHeaderLine',
        )
        with self.assertRaises(ValidationError) as ctx:
            rule.full_clean()
        self.assertIn('temporary_headers', ctx.exception.message_dict)

    @patch('HealthChecker.tasks.requests.get')
    def test_make_http_call_sends_temporary_headers_without_saving_to_header_table(self, mock_get):
        perm = Header.objects.create(key='X-Permanent', value='perm-val')
        rule = HealthCheckRule.objects.create(
            name='Temp Header GET',
            url='https://example.com/status',
            http_method='get',
            temporary_headers='X-Source-IP: 1.2.3.4\nX-Source-Port: 54321',
            expected_response_code='200',
            expected_response_body='ok',
        )
        rule.headers.add(perm)

        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.content = b'{"status": "ok"}'
        mock_resp.json.return_value = {'status': 'ok'}
        mock_resp.elapsed = timedelta(milliseconds=42)
        mock_get.return_value = mock_resp

        make_http_call(rule.id)

        self.assertEqual(Header.objects.count(), 1)
        mock_get.assert_called_once_with(
            'https://example.com/status',
            cert=None,
            headers={
                'X-Permanent': 'perm-val',
                'X-Source-IP': '1.2.3.4',
                'X-Source-Port': '54321',
            },
            verify=False,
        )
        record = HealthCheckRecord.objects.get(health_check_rule=rule)
        self.assertTrue(record.success)
        self.assertIn('-H "X-Permanent: perm-val"', record.request)
        self.assertIn('-H "X-Source-IP: 1.2.3.4"', record.request)
        self.assertIn('-H "X-Source-Port: 54321"', record.request)

    @patch('HealthChecker.tasks.r')
    @patch('HealthChecker.tasks.requests.post')
    def test_make_http_call_temporary_headers_override_and_resolve_placeholders(self, mock_post, mock_redis):
        mock_redis.get.side_effect = lambda key: {'api_token': 'secret-tok', 'dyn_ip': '192.0.2.10'}.get(key)
        perm_env = Header.objects.create(key='X-Env', value='prod')
        perm_auth = Header.objects.create(key='Authorization', value='Bearer {{api_token}}')
        rule = HealthCheckRule.objects.create(
            name='Temp Header POST',
            url='https://example.com/submit',
            http_method='post',
            temporary_headers='{"X-Env": "staging", "X-Client-IP": "{{dyn_ip}}"}',
            request_body='{"ping": true}',
            expected_response_code='200',
            expected_response_body='ok',
        )
        rule.headers.add(perm_env, perm_auth)

        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.content = b'{"result": "ok"}'
        mock_resp.json.return_value = {'result': 'ok'}
        mock_resp.elapsed = timedelta(milliseconds=15)
        mock_post.return_value = mock_resp

        make_http_call(rule.id)

        self.assertEqual(Header.objects.count(), 2)
        mock_post.assert_called_once_with(
            'https://example.com/submit',
            data='{"ping": true}',
            cert=None,
            headers={
                'X-Env': 'staging',
                'Authorization': 'Bearer secret-tok',
                'X-Client-IP': '192.0.2.10',
            },
            verify=False,
        )
        record = HealthCheckRecord.objects.get(health_check_rule=rule)
        self.assertTrue(record.success)
        self.assertIn('-H "X-Env: staging"', record.request)
        self.assertNotIn('X-Env: prod', record.request)

    def test_make_http_call_invalid_temporary_headers_records_error(self):
        rule = HealthCheckRule.objects.create(
            name='Invalid Temp Header Rule',
            url='https://example.com/broken',
            http_method='get',
            temporary_headers='{"broken": ',
        )
        make_http_call(rule.id)

        record = HealthCheckRecord.objects.get(health_check_rule=rule)
        self.assertFalse(record.success)
        self.assertTrue(record.error)
        self.assertIn('Invalid JSON', record.error_description)

    def test_admin_form_includes_and_validates_temporary_headers(self):
        request = RequestFactory().get('/admin/HealthChecker/healthcheckrule/add/')
        request.user = User.objects.create_superuser('tester', 'tester@example.com', 'pass12345')
        model_admin = HealthCheckRuleAdmin(HealthCheckRule, admin.site)
        form_cls = model_admin.get_form(request)
        self.assertIn('headers', form_cls.base_fields)
        self.assertIn('temporary_headers', form_cls.base_fields)

        invalid_form = form_cls(
            data={
                'name': 'Admin Rule',
                'url': 'https://example.com/test',
                'http_method': 'get',
                'temporary_headers': 'bad header without colon',
            }
        )
        self.assertFalse(invalid_form.is_valid())
        self.assertIn('temporary_headers', invalid_form.errors)

        valid_form = form_cls(
            data={
                'name': 'Admin Rule',
                'url': 'https://example.com/test',
                'http_method': 'get',
                'temporary_headers': 'X-Source-IP: 10.1.2.3',
            }
        )
        self.assertTrue(valid_form.is_valid(), valid_form.errors)

    def test_duplicate_all_preserves_temporary_headers(self):
        rule = HealthCheckRule.objects.create(
            name='Original',
            url='https://example.com/test',
            temporary_headers='X-Source-Port: 9000',
        )
        request = RequestFactory().post('/admin/HealthChecker/healthcheckrule/')
        duplicate_all(
            HealthCheckRuleAdmin(HealthCheckRule, admin.site),
            request,
            HealthCheckRule.objects.filter(pk=rule.pk),
        )
        self.assertEqual(Header.objects.count(), 0)
        copy_rule = HealthCheckRule.objects.get(name='Copy of Original')
        self.assertEqual(copy_rule.temporary_headers, 'X-Source-Port: 9000')