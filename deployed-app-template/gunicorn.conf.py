"""Gunicorn config for the deployed workflow app."""

bind = "0.0.0.0:8000"
workers = 4
worker_class = "sync"
# Long-running uploads occasionally take >30s — keep timeout generous
# but still bounded so a stuck worker eventually restarts.
timeout = 120
accesslog = "-"
errorlog = "-"
