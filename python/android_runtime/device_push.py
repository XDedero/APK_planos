"""Local substitute for the browser push transport.

The Android scheduler reads the authorized shared inbox instead of registering
a Web Push subscription from the embedded WebView.
"""
from threading import Event

push_worker_wakeup = Event()


def public_key():
    return ''


def reset_push(notifications):
    return None


def deliver_push_notifications(**kwargs):
    return None


def validate_subscription(value):
    raise ValueError('Usa los avisos de Android en este dispositivo.')
