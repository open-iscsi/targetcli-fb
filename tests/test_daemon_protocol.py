import io
import struct
import unittest
from contextlib import redirect_stderr, redirect_stdout
from types import SimpleNamespace
from unittest.mock import Mock, patch

from configshell.console import Console

from targetcli import targetcli_shell
from targetcli.daemon_protocol import (
    END,
    MAGIC,
    PATH,
    STDERR,
    STDOUT,
    ProtocolError,
    StreamRecorder,
    encode_reply,
    encode_request,
    read_reply,
    read_request,
)
from targetcli.targetclid import TargetCLI


class FakeSocket:
    '''Serves a fixed byte string in small pieces to exercise reassembly.'''

    def __init__(self, data, piece=3, connect_error=None):
        self._data = data
        self._piece = piece
        self._connect_error = connect_error
        self.sent = []
        self.closed = False

    def recv(self, size):
        chunk = self._data[:min(size, self._piece)]
        self._data = self._data[len(chunk):]
        return chunk

    def send(self, data):
        self.sent.append(data)

    def sendall(self, data):
        self.sent.append(data)

    def connect(self, path):
        if self._connect_error:
            raise self._connect_error

    def close(self):
        self.closed = True

    def settimeout(self, timeout):
        pass

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()


class ProtocolTest(unittest.TestCase):
    def test_round_trip_keeps_order_and_markers_in_payload(self):
        records = [(STDOUT, "STDERR: not a marker\nSTDOUT: neither\n"),
                   (STDERR, "boom\n"),
                   (STDOUT, "  indented\n\n")]
        self.assertEqual(read_reply(FakeSocket(encode_reply(records))), records)

    def test_multibyte_text_split_across_recv_calls(self):
        records = [(STDOUT, "äöü€" * 50)]
        self.assertEqual(read_reply(FakeSocket(encode_reply(records), piece=1)), records)

    def test_empty_reply(self):
        self.assertEqual(read_reply(FakeSocket(MAGIC + END)), [])

    def test_old_daemon_reply_is_rejected(self):
        with self.assertRaises(ProtocolError):
            read_reply(FakeSocket(b'\x05\x00\x00\x00hello'))

    def test_unknown_tag_is_rejected(self):
        with self.assertRaises(ProtocolError):
            read_reply(FakeSocket(MAGIC + b'X' + END))

    def test_invalid_utf8_is_rejected(self):
        with self.assertRaises(ProtocolError):
            read_reply(FakeSocket(MAGIC + STDOUT + b'\x00\x00\x00\x02\xff\xfe' + END))

    def test_truncated_reply_is_rejected(self):
        with self.assertRaises(ProtocolError):
            read_reply(FakeSocket(encode_reply([(STDOUT, "hello")])[:-3]))

    def test_unencodable_text_is_escaped(self):
        records = [(STDOUT, "/srv/\udcff\n")]
        self.assertEqual(read_reply(FakeSocket(encode_reply(records))), [(STDOUT, "/srv/\\udcff\n")])

    def test_non_str_write_is_rejected_without_recording(self):
        records = []
        with self.assertRaises(TypeError):
            StreamRecorder(STDOUT, records).write(b"bytes")
        self.assertEqual(records, [])

    def test_consecutive_writes_to_a_stream_are_merged(self):
        records = []
        out = StreamRecorder(STDOUT, records)
        err = StreamRecorder(STDERR, records)
        out.write("a")
        out.write("b")
        err.write("c")
        out.write("")
        out.write("d")
        self.assertEqual(read_reply(FakeSocket(encode_reply(records))),
                         [(STDOUT, "ab"), (STDERR, "c"), (STDOUT, "d")])
        with self.assertRaises(OSError):
            out.fileno()  # configshell's get_width() relies on this


class ClientThreadTest(unittest.TestCase):
    def run_daemon(self, commands, run_cmdline):
        targetcli, connection = self.start_daemon(encode_request(commands), run_cmdline)
        targetcli.client_thread(connection)
        self.assertTrue(connection.closed)
        *records, path = read_reply(FakeSocket(b''.join(connection.sent), piece=4096))
        self.assertEqual(path, (PATH, "/iscsi"))
        return records

    def start_daemon(self, request, run_cmdline):
        targetcli = TargetCLI.__new__(TargetCLI)
        orig_out, orig_err = io.StringIO(), io.StringIO()
        targetcli.con = SimpleNamespace(_stdout=orig_out, _stderr=orig_err)
        targetcli.shell = Mock()
        targetcli.shell.run_cmdline.side_effect = lambda cmd: run_cmdline(targetcli.con, cmd)
        targetcli.shell._current_node = SimpleNamespace(path="/iscsi")
        connection = FakeSocket(request)
        self.addCleanup(self.assertIs, targetcli.con._stdout, orig_out)
        self.addCleanup(self.assertIs, targetcli.con._stderr, orig_err)
        return targetcli, connection

    def assert_no_command_and_closed(self, request):
        targetcli, connection = self.start_daemon(request, None)
        targetcli.client_thread(connection)
        self.assertEqual(connection.sent, [])
        targetcli.shell.run_cmdline.assert_not_called()
        self.assertTrue(connection.closed)

    def test_client_disconnect_ends_the_session(self):
        self.assert_no_command_and_closed(b'')

    def test_incomplete_request_runs_nothing(self):
        self.assert_no_command_and_closed(encode_request(["ls", "delete x"])[:-1])

    def test_old_client_is_told_to_update_in_its_format(self):
        targetcli, connection = self.start_daemon(b'cd /%ls' + b'-END@OF@DATA-', None)
        targetcli.client_thread(connection)
        targetcli.shell.run_cmdline.assert_not_called()
        self.assertTrue(connection.closed)
        reply = b''.join(connection.sent)
        (length,) = struct.unpack('i', reply[:4])
        self.assertEqual(length, len(reply) - 4)
        self.assertIn(b"Please update targetcli", reply[4:])
        self.assertEqual(connection.recv(1), b'')  # the goodbye was read

    def test_streams_are_recorded_in_order(self):
        def run(con, cmd):
            con._stdout.write(f"out {cmd}\n")
            con._stderr.write(f"err {cmd}\n")

        self.assertEqual(self.run_daemon(["a", "b"], run),
                         [(STDOUT, "out a\n"), (STDERR, "err a\n"),
                          (STDOUT, "out b\n"), (STDERR, "err b\n")])

    def test_commands_are_run_verbatim(self):
        commands = ["set auth password=ab%cd", "ls /%cd", "x" * 70000]
        targetcli, connection = self.start_daemon(encode_request(commands), lambda _con, _cmd: None)
        targetcli.client_thread(connection)
        # Only these: running 'pwd' for the path would add log output to it
        self.assertEqual([call.args[0] for call in targetcli.shell.run_cmdline.call_args_list], commands)

    def test_exception_goes_to_stderr_and_streams_are_restored(self):
        def run(con, _cmd):
            con._stdout.write("partial\n")
            raise RuntimeError("bad command")

        self.assertEqual(self.run_daemon(["x", "not run"], run),
                         [(STDOUT, "partial\n"), (STDERR, "bad command\n")])

    def test_non_str_write_is_reported_as_error(self):
        def run(con, _cmd):
            con._stdout.write("ok\n")
            con._stdout.write(b"bytes")

        self.assertEqual(self.run_daemon(["x"], run),
                         [(STDOUT, "ok\n"), (STDERR, "write() argument must be str, not bytes\n")])

    def test_client_gone_before_reply_closes_the_connection(self):
        targetcli, connection = self.start_daemon(encode_request(["x"]), lambda _con, _cmd: None)
        connection.sendall = Mock(side_effect=BrokenPipeError)
        targetcli.client_thread(connection)
        self.assertTrue(connection.closed)


class CallDaemonTest(unittest.TestCase):
    def call(self, records, commands, interactive, reply=None, connect_error=None):
        if reply is None:
            reply = encode_reply(records)
        sock = self.sock = FakeSocket(reply, connect_error=connect_error)
        out, err, combined = io.StringIO(), io.StringIO(), io.StringIO()

        class Tee(io.StringIO):
            def __init__(self, own):
                super().__init__()
                self.own = own

            def write(self, text):
                combined.write(text)
                return self.own.write(text)

        stdout, stderr = Tee(out), Tee(err)
        # A real console without color, where render_text() returns its
        # argument unchanged, so non-str messages would crash display()
        con = Console(stdout=stdout, stderr=stderr)
        shell = SimpleNamespace(con=con)
        path, exit_code = "", None
        with patch.object(targetcli_shell.socket, 'socket', return_value=sock), \
             redirect_stdout(stdout), redirect_stderr(stderr):
            try:
                path = targetcli_shell.call_daemon(shell, commands, interactive)
            except SystemExit as e:
                exit_code = e.code
        self.assertTrue(sock.closed)
        return path, out.getvalue(), err.getvalue(), combined.getvalue(), exit_code

    def test_output_containing_markers_is_printed_verbatim(self):
        text = "o- / name=STDERR:x STDOUT: y\n  indented\n"
        path, out, err, _, code = self.call([(STDOUT, text)], ["ls"], False)
        self.assertEqual((path, out, err, code), ("", text, "", None))

    def test_error_exits_non_zero_and_keeps_order(self):
        records = [(STDOUT, "first\n"), (STDERR, "oops\n"), (STDOUT, "second\n")]
        _, out, err, combined, code = self.call(records, ["a", "b"], False)
        self.assertEqual(code, 1)
        self.assertEqual((out, err), ("first\nsecond\n", "oops\n"))
        self.assertEqual(combined, "first\noops\nsecond\n")

    def sent_commands(self):
        return read_request(FakeSocket(b''.join(self.sock.sent)))

    def test_request_carries_commands_verbatim(self):
        self.call([], ["set auth password=ab%cd", "ls"], False)
        self.assertEqual(self.sent_commands(), ["cd /", "set auth password=ab%cd", "ls"])

    def test_interactive_commands_are_sent_unchanged(self):
        self.call([], ["cd /iscsi"], True)
        self.assertEqual(self.sent_commands(), ["cd /iscsi"])

    def test_error_does_not_exit_in_interactive_mode(self):
        _, _, err, _, code = self.call([(STDERR, "oops\n")], ["ls"], True)
        self.assertEqual((err, code), ("oops\n", None))

    def test_prompt_path_comes_from_path_record(self):
        records = [(STDOUT, "/looks/like/a/path\n"), (PATH, "/iscsi")]
        path, out, _, _, _ = self.call(records, ["ls"], True)
        self.assertEqual((path, out), ("/iscsi", "/looks/like/a/path\n"))

    def test_output_around_failed_cd_is_printed_in_order(self):
        records = [(STDOUT, "/backstores\n"), (STDERR, "No such path /nope\n"), (PATH, "/")]
        path, out, err, combined, code = self.call(records, ["ls /", "cd /nope"], True)
        self.assertEqual((path, code), ("/", None))
        self.assertEqual(combined, "/backstores\nNo such path /nope\n")
        self.assertEqual((out, err), ("/backstores\n", "No such path /nope\n"))

    def test_reply_without_path_yields_no_path(self):
        path, out, _, _, _ = self.call([(STDOUT, "/iscsi\n")], ["ls"], True)
        self.assertEqual((path, out), ("", "/iscsi\n"))

    def test_old_daemon_reply_reports_error_and_exits(self):
        _, out, err, _, code = self.call(None, ["ls"], False, reply=b'\x05\x00\x00\x00hello')
        self.assertEqual((out, code), ("", 1))
        self.assertIn("please restart targetclid", err)

    def test_connection_failure_reports_error_and_exits(self):
        _, out, err, _, code = self.call(None, ["ls"], False, reply=b'',
                                         connect_error=FileNotFoundError(2, "No such file or directory"))
        self.assertEqual((out, code), ("", 1))
        self.assertIn("No such file or directory", err)
        self.assertIn("targetclid daemon is running", err)


class SwitchToDaemonTest(unittest.TestCase):
    def switch(self, lines, interactive):
        '''Types the lines, then Ctrl-D, and returns the requests sent.'''
        shell = SimpleNamespace(con=Console(stdout=io.StringIO()))
        with patch.object(targetcli_shell, 'call_daemon', return_value="/") as call_daemon, \
             patch.object(targetcli_shell, 'readline'), \
             patch.object(targetcli_shell.sys, 'argv', ["targetcli"]), \
             patch('builtins.input', side_effect=[*lines, EOFError]), \
             self.assertRaises(SystemExit) as caught:
            targetcli_shell.switch_to_daemon(shell, interactive)
        self.assertEqual(caught.exception.code, 0)
        return [call.args[1] for call in call_daemon.call_args_list]

    def test_end_of_input_exits_interactive_mode(self):
        self.assertEqual(self.switch(["ls"], True), [[], ["ls"]])

    def test_end_of_input_runs_the_batch(self):
        self.assertEqual(self.switch(["cd /iscsi", "ls"], False), [["cd /iscsi", "ls", "exit"]])
        self.assertEqual(self.switch(["ls", "exit"], False), [["ls", "exit"]])


if __name__ == '__main__':
    unittest.main()
