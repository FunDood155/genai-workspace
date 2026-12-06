"""Bounded, app-local clients initialized on first use."""
from http.cookiejar import CookieJar, DefaultCookiePolicy
from threading import Lock
from weakref import finalize

import httpx
from psycopg.rows import dict_row
from psycopg_pool import ConnectionPool
from werkzeug.exceptions import ServiceUnavailable


class RejectCookies(DefaultCookiePolicy):
    def set_ok(self, cookie, request):
        return False


class Connections:
    def __init__(self, config):
        self.dsn = config["DATABASE_URL"]
        self.sizes = {"work": config["DB_POOL_SIZE"], "lease": config["DB_LEASE_POOL_SIZE"]}
        self.options = {
            "timeout": config["DB_POOL_TIMEOUT"],
            "max_idle": config["DB_POOL_MAX_IDLE"],
            "max_lifetime": config["DB_POOL_MAX_LIFETIME"],
        }
        self._lock = Lock()
        self._closed = False
        self._pools = {}
        self._http = {}

    def database(self, kind):
        if not self.dsn:
            raise ServiceUnavailable("Configure the workspace database connection.")
        with self._lock:
            self._check_open()
            if kind not in self._pools:
                size = self.sizes[kind]
                pool = ConnectionPool(
                    conninfo=self.dsn, open=False, min_size=0, max_size=size,
                    max_waiting=max(4, size * 2), num_workers=1,
                    kwargs={"row_factory": dict_row, "connect_timeout": 4, "prepare_threshold": None},
                    **self.options,
                )
                pool.open()
                self._pools[kind] = pool
            return self._pools[kind]

    def http(self, service):
        with self._lock:
            self._check_open()
            if service not in self._http:
                self._http[service] = httpx.Client(
                    limits=httpx.Limits(max_connections=8, max_keepalive_connections=4,
                                        keepalive_expiry=30),
                    cookies=CookieJar(policy=RejectCookies()),
                )
            return self._http[service]

    def _check_open(self):
        if self._closed:
            raise ServiceUnavailable("The workspace connection resources are closed.")

    def close(self):
        with self._lock:
            self._closed = True
            pools, clients = self._pools, self._http
            self._pools, self._http = {}, {}
        for pool in pools.values():
            pool.close(timeout=1)
        for client in clients.values():
            client.close()


def init_connections(app):
    resources = Connections(app.config)
    app.extensions["workspace_connections"] = resources
    finalize(app, resources.close)
