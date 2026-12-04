"""Concurrent real loopback announces must not invalidate the tracker's compact peer iteration.

Only HTTP is exercised: no seeder, libtorrent session, application or download worker starts.
This regression does not establish the cause of the earlier T7 metadata timeout.
"""
import http.client
import ipaddress
import socket
import sys
import threading
import traceback
from urllib.parse import quote_from_bytes

import pytest

import bt_local as BL
from cozone.core import torrent_meta as TM


WAIT = 8.0


@pytest.fixture
def tracker_http_race(og_tmp, fresh_appdata, monkeypatch):
    assert fresh_appdata.is_relative_to(og_tmp), 'the HTTP vector owns its isolated test profile'
    lock = threading.RLock()
    entered, release = threading.Event(), threading.Event()
    handlers, clients, connections, servers = {}, [], [], []
    observation = dict(responses={}, server_errors=[], gate_count=0, gate_released=False,
                       C_completed_before_release=False)
    b_address = None
    original_aton = socket.inet_aton
    tracker = None
    cleanup_errors = []

    def check_compact(body, own_port):
        value = TM.bdecode(body)
        assert isinstance(value, dict) and type(value.get(b'interval')) is int and value[b'interval'] > 0
        compact = value.get(b'peers')
        assert isinstance(compact, bytes) and len(compact) % 6 == 0
        decoded = []
        for offset in range(0, len(compact), 6):
            host = str(ipaddress.IPv4Address(compact[offset:offset + 4]))
            port = int.from_bytes(compact[offset + 4:offset + 6], 'big')
            assert host == '127.0.0.1' and 1 <= port <= 65535 and port != own_port
            decoded.append((host, port))
        assert len(decoded) == len(set(decoded))
        return decoded

    def request(label, port, stopped=False):
        nonlocal b_address
        conn = http.client.HTTPConnection('127.0.0.1', tracker.httpd.server_address[1], timeout=5)
        with lock:
            connections.append(conn)
        result = dict(status=None, valid=False, advertised_port=port)
        try:
            conn.connect()
            address = tuple(conn.sock.getsockname())
            with lock:
                if label == 'B':
                    b_address = address
            result['client_address'] = address
            target = ('/announce?info_hash=' + quote_from_bytes(bytes(range(20)), safe='')
                      + '&port=' + str(port) + '&compact=1&left=12345&event='
                      + ('stopped' if stopped else 'started'))
            conn.request('GET', target)
            response = conn.getresponse()
            body = response.read(4097)
            result.update(status=response.status, body_hex=body.hex())
            assert len(body) <= 4096 and response.status == 200
            result['peers'] = check_compact(body, port)
            result['valid'] = True
        except Exception as exc:
            result.update(exception_type=type(exc).__name__, exception=str(exc))
        finally:
            conn.close()
            with lock:
                observation['responses'][label] = result

    def gated_aton(host):
        current = threading.current_thread()
        with lock:
            pause = handlers.get(current) == b_address and b_address is not None and not observation['gate_count']
            if pause:
                observation['gate_count'] += 1
        if pause:
            entered.set()
            observation['gate_released'] = release.wait(WAIT)
            assert observation['gate_released'], 'the diagnostic barrier was not released'
        return original_aton(host)

    def drive(mode):
        request('prime', 41001)
        assert observation['responses']['prime']['valid'], observation
        first = threading.Thread(target=request, args=('B', 41002), name='v022-tracker-client-B', daemon=True)
        clients.append(first)
        first.start()
        assert entered.wait(WAIT), 'B never reached compact peer encoding'
        second = threading.Thread(target=request,
            args=('C', 41003 if mode == 'add-port' else 41001, mode == 'remove-existing-port'),
            name='v022-tracker-client-C', daemon=True)
        clients.append(second)
        second.start()
        second.join(WAIT)
        assert not second.is_alive() and observation['responses'].get('C', {}).get('valid'), observation
        observation['C_completed_before_release'] = True
        release.set()
        first.join(WAIT)
        assert not first.is_alive(), observation
        return observation

    def join_owned(thread):
        try:
            thread.join(WAIT)
        except Exception as exc:
            cleanup_errors.append(repr(exc))

    try:
        before = set(threading.enumerate())
        tracker = BL.MiniTracker()
        servers = [thread for thread in threading.enumerate()
                   if thread not in before and thread.name == 'mini-tracker']
        assert len(servers) == 1, 'identify only the server created by this fixture'
        original_finish, original_error = tracker.httpd.finish_request, tracker.httpd.handle_error

        def observed_finish(sock, address):
            with lock:
                handlers[threading.current_thread()] = tuple(address)
            return original_finish(sock, address)

        def observed_error(sock, address):
            typ, value, _tb = sys.exc_info()
            with lock:
                observation['server_errors'].append(dict(exception_type=typ.__name__ if typ else None,
                    exception=str(value), traceback=traceback.format_exc(), client_address=tuple(address)))
            return original_error(sock, address)

        monkeypatch.setattr(tracker.httpd, 'finish_request', observed_finish)
        monkeypatch.setattr(tracker.httpd, 'handle_error', observed_error)
        monkeypatch.setattr(socket, 'inet_aton', gated_aton)
        yield drive
    finally:
        release.set()
        try:
            for conn in connections:
                try:
                    conn.close()
                except Exception as exc:
                    cleanup_errors.append(repr(exc))
            for thread in clients:
                join_owned(thread)
            closers = []
            if tracker is not None:
                def close_server():
                    try:
                        tracker.close()
                    except Exception as exc:
                        cleanup_errors.append(repr(exc))
                    finally:
                        try:
                            tracker.httpd.server_close()
                        except Exception as exc:
                            cleanup_errors.append(repr(exc))
                closer = threading.Thread(target=close_server, name='v022-tracker-close', daemon=True)
                closers.append(closer)
                closer.start()
                join_owned(closer)
            for thread in servers:
                join_owned(thread)
            with lock:
                owned_handlers = list(handlers)
            for thread in owned_handlers:
                join_owned(thread)
            owned = clients + servers + closers + owned_handlers
            assert not cleanup_errors, cleanup_errors
            assert not [thread.name for thread in owned if thread.is_alive()], 'owned HTTP threads did not finish'
        finally:
            # Restore even if cleanup assertions fail; the next test must never inherit this barrier.
            socket.inet_aton = original_aton


@pytest.mark.parametrize('mode', ['add-port', 'remove-existing-port'])
def test_concurrent_announces_return_valid_compact_responses_without_self_peers(tracker_http_race, mode):
    observed = tracker_http_race(mode)
    assert observed['gate_count'] == 1 and observed['gate_released'] and observed['C_completed_before_release']
    assert all(observed['responses'][label]['status'] == 200 and observed['responses'][label]['valid']
               for label in ('B', 'C')), observed
    assert observed['server_errors'] == [], observed
