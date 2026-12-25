"""HTTP requests that may only reach the public internet.

Checking a host name before the request is not enough: the name can point
somewhere else by the time the connection is made. Here the address of the
opened connection itself is checked, before a single byte is sent over it.
"""
import ipaddress

import requests
import urllib3
from requests.adapters import HTTPAdapter


class PrivateAddress(requests.ConnectionError):
    """The host name led to an address that is not on the public internet."""


def is_public(address):
    ip = ipaddress.ip_address(address.split('%')[0])
    ip = getattr(ip, 'ipv4_mapped', None) or ip
    return ip.is_global and not ip.is_multicast


class _Refused(Exception):
    pass


def _checked(sock, host):
    address = sock.getpeername()[0]
    if not is_public(address):
        sock.close()
        raise _Refused(f'{host} leads to a private address')
    return sock


class _HTTPConnection(urllib3.connection.HTTPConnection):
    def _new_conn(self):
        return _checked(super()._new_conn(), self.host)


class _HTTPSConnection(urllib3.connection.HTTPSConnection):
    def _new_conn(self):
        return _checked(super()._new_conn(), self.host)


class _HTTPPool(urllib3.HTTPConnectionPool):
    ConnectionCls = _HTTPConnection


class _HTTPSPool(urllib3.HTTPSConnectionPool):
    ConnectionCls = _HTTPSConnection


class _PublicOnly(HTTPAdapter):
    def init_poolmanager(self, *args, **kwargs):
        super().init_poolmanager(*args, **kwargs)
        self.poolmanager.pool_classes_by_scheme = {'http': _HTTPPool, 'https': _HTTPSPool}

    def send(self, request, **kwargs):
        try:
            return super().send(request, **kwargs)
        except _Refused as exc:
            raise PrivateAddress(str(exc), request=request) from None


def request(method, url, allow_private=False, **kwargs):
    """requests.request, refused when the connection lands on a private address."""
    session = requests.Session()
    if not allow_private:
        adapter = _PublicOnly()
        session.mount('http://', adapter)
        session.mount('https://', adapter)
    if kwargs.get('stream'):
        return session.request(method, url, **kwargs)   # the caller closes the response
    with session:
        return session.request(method, url, **kwargs)


__all__ = ['PrivateAddress', 'is_public', 'request']
