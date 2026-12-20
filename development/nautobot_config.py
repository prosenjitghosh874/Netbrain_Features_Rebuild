"""Local development / test settings. Not used on Nautobot Cloud."""

import os

from nautobot.core.settings import *  # noqa: F401,F403 pylint: disable=wildcard-import,unused-wildcard-import
from nautobot.core.settings_funcs import parse_redis_connection

SECRET_KEY = os.getenv("NAUTOBOT_SECRET_KEY", "dev-only-secret-key-change-me-0123456789abcdefghijklmnop")
ALLOWED_HOSTS = ["*"]
DEBUG = True
DATABASES = {
    "default": {
        "NAME": os.getenv("NAUTOBOT_DB_NAME", "nautobot"),
        "USER": os.getenv("NAUTOBOT_DB_USER", "nautobot"),
        "PASSWORD": os.getenv("NAUTOBOT_DB_PASSWORD", "nautobot"),
        "HOST": os.getenv("NAUTOBOT_DB_HOST", "localhost"),
        "PORT": os.getenv("NAUTOBOT_DB_PORT", "5432"),
        "ENGINE": "django.db.backends.postgresql",
    }
}
CACHES = {
    "default": {
        "BACKEND": "django_redis.cache.RedisCache",
        "LOCATION": parse_redis_connection(redis_database=1),
        "OPTIONS": {"CLIENT_CLASS": "django_redis.client.DefaultClient"},
    }
}

PLUGINS = ["nautobot_plugin_nornir", "nautobot_golden_config", "nautobot_network_state"]
PLUGINS_CONFIG = {
    "nautobot_plugin_nornir": {
        "nornir_settings": {
            "credentials": "nautobot_plugin_nornir.plugins.credentials.env_vars.CredentialsEnvVars",
            "runner": {"plugin": "threaded", "options": {"num_workers": 20}},
        },
    },
    "nautobot_golden_config": {},
    "nautobot_network_state": {"retention_days": 90},
}
