import json

from django.core.exceptions import ValidationError
from django.db import models
from django.conf import settings
import redis


r = redis.Redis(host=settings.AWT_REDIS_HOST, port=settings.AWT_REDIS_PORT, db=1, decode_responses=True)


def parse_temporary_headers(raw_headers):
    """Parse per-rule temporary headers from a JSON object or 'Key: Value' lines."""
    if not raw_headers or not raw_headers.strip():
        return {}

    text = raw_headers.strip()
    if text.startswith('{') or text.startswith('['):
        try:
            parsed = json.loads(text)
        except json.JSONDecodeError as exc:
            raise ValueError('Invalid JSON in temporary headers: {}'.format(exc))
        if not isinstance(parsed, dict):
            raise ValueError('Temporary headers JSON must be an object mapping header names to values.')
        headers = {}
        for key, value in parsed.items():
            key_str = str(key).strip()
            if not key_str:
                raise ValueError('Temporary header name cannot be empty.')
            headers[key_str] = '' if value is None else str(value)
        return headers

    headers = {}
    for line in text.splitlines():
        line = line.strip()
        if not line:
            continue
        if ':' not in line:
            raise ValueError('Invalid header line "{}": expected "Key: Value" format or JSON object.'.format(line))
        key, value = line.split(':', 1)
        key = key.strip()
        if not key:
            raise ValueError('Temporary header name cannot be empty in line "{}".'.format(line))
        headers[key] = value.strip()
    return headers


class Header(models.Model):
    key = models.CharField(max_length=100)
    value = models.CharField(max_length=1024)

    def __str__(self):
        return self.key + " : " + self.value


class EnvironmentVariable(models.Model):
    key = models.CharField(max_length=100, unique=True)
    value = models.CharField(max_length=1024)

    def __str__(self):
        return self.key + " : " + self.value

    def save(self, *args, **kwargs):
        r.set(self.key, self.value)
        super(EnvironmentVariable, self).save(*args, **kwargs)

    def delete(self, *args, **kwargs):
        r.delete(self.key)
        super(EnvironmentVariable, self).delete(*args, **kwargs)


class ClientCertificate(models.Model):
    name = models.CharField(max_length=100)
    client_cert = models.FileField(help_text='Use .pem cert file', upload_to='certificates/')
    client_key = models.FileField(help_text='Use .pem key file', upload_to='certificates/', blank=True, null=True)

    def __str__(self):
        return self.name


class HealthCheckRule(models.Model):
    name = models.CharField(max_length=100)
    url = models.CharField(max_length=4096)
    http_method = models.CharField(
        max_length=8,
        choices=[
            ('get', 'GET'),
            ('post', 'POST')
        ],
        default='get',
    )
    headers = models.ManyToManyField(Header, blank=True)
    temporary_headers = models.TextField(
        blank=True,
        null=True,
        help_text='Headers not saved in the Header table. Use JSON (e.g. {"Key": "Value"}) or one "Key: Value" per line.',
    )
    request_body = models.TextField(blank=True, null=True)
    client_certificate = models.ForeignKey(ClientCertificate, on_delete=models.SET_NULL, blank=True, null=True)
    expected_response_code = models.CharField(max_length=8, help_text='Regular Expression', default='200', blank=True,
                                              null=True)
    expected_response_body = models.TextField(help_text='Regular Expression', default='.*', blank=True, null=True)
    enable = models.BooleanField(default=True)
    output_variables = models.TextField(help_text='keys seperated by comma', default='', blank=True, null=True)
    run_after = models.ForeignKey('HealthCheckRule', on_delete=models.SET_NULL, related_name='nexts', blank=True,
                                  null=True)
    description = models.TextField(blank=True, null=True)

    def clean(self):
        super().clean()
        try:
            parse_temporary_headers(self.temporary_headers)
        except ValueError as exc:
            raise ValidationError({'temporary_headers': str(exc)})

    def __str__(self):
        return self.name


class HealthCheckRecord(models.Model):
    request = models.TextField(blank=True, null=True)
    timestamp = models.DateTimeField(auto_now_add=True)
    response_code = models.CharField(max_length=8, blank=True, null=True)
    response_body = models.TextField(blank=True, null=True)
    response_delay = models.FloatField(blank=True, null=True)
    health_check_rule = models.ForeignKey(HealthCheckRule, on_delete=models.SET_NULL, blank=True, null=True)
    success = models.BooleanField(blank=True, null=True)
    error = models.BooleanField(blank=True, null=True)
    error_description = models.TextField(blank=True, null=True)

    def __str__(self):
        return self.health_check_rule.name + " " + str(self.success) + " " + str(self.timestamp)
