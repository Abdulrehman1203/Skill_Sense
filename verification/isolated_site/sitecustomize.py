"""Network guard inherited only by explicitly launched verification children."""
import ipaddress
import os
import socket

if os.environ.get('BACKEND_TEST_NETWORK_GUARD') == '1':
    connect, connect_ex = socket.socket.connect, socket.socket.connect_ex

    def check(address):
        if isinstance(address, tuple):
            try:
                local = address[0] == 'localhost' or ipaddress.ip_address(address[0]).is_loopback
            except ValueError:
                local = False
            if not local:
                raise OSError('External network blocked by verification subprocess guard')

    def guarded_connect(self, address):
        check(address)
        return connect(self, address)

    def guarded_connect_ex(self, address):
        check(address)
        return connect_ex(self, address)

    socket.socket.connect = guarded_connect
    socket.socket.connect_ex = guarded_connect_ex
