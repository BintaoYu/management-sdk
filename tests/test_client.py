"""Protocol tests against loopback TCP and UDP fixtures."""
import socket
import socketserver
import struct
import json
import threading
import time
import unittest
from unittest.mock import patch
from management_sdk import ManagementClient, ManagementError


class ProtocolTests:
    protocol = "tcp"

    def test_topology_plan_apply_recovery_preserve_reviewed_identity(self):
        changes = [{'operation': 'DELETE', 'type': 'Event', 'source': 'A.OUT', 'destination': 'B.IN'}]
        plan = {'expected_revision': 7, 'plan_sha256': 'd' * 64, 'activation_id': 'active-one'}
        self.reply = lambda p, b: (200, plan if p == 'topology/plan' else {'completed': True})
        self.assertEqual(self.client.plan_topology_update(changes, expected_revision=7), plan)
        self.client.apply_topology_update(changes, **plan, timeout_ms=12000)
        self.assertEqual(self.calls[-1][1], {'changes': changes, **plan, 'timeout_ms': 12000})
        self.client.recover_topology_update('transaction-one', action='finish')
        self.assertEqual(self.calls[-1][1], {'transaction_id': 'transaction-one', 'action': 'finish', 'timeout_ms': 5000})
        self.assertEqual([p for p, _, _ in self.calls], ['session', 'topology/plan', 'topology/apply', 'topology/recover'])
        self.assertTrue(all(h['context'] == self.context for p, b, h in self.calls[1:]))

    def test_single_request_batch_uses_one_write(self):
        changes = [{"operation": "DELETE", "type": "Event", "source": "A.OUT", "destination": "B.IN"},
                   {"operation": "CREATE", "type": "Event", "source": "A.OUT", "destination": "C.IN"}]
        self.client.apply_topology_update(changes, expected_revision=7, activation_id="act", plan_and_apply=True)
        self.assertEqual([path for path, _, _ in self.calls], ["session", "topology/apply"])
        self.assertEqual(self.calls[-1][1]["changes"], changes)
        self.assertNotIn("plan_sha256", self.calls[-1][1])
        with self.assertRaises(ValueError):
            self.client.apply_topology_update(changes, expected_revision=7, activation_id="act",
                                              plan_and_apply=True, plan_sha256="a" * 64)

    def test_topology_timeout_separates_validation_from_unknown_writes(self):
        self.client.list_instances()
        self.client.timeout = .02
        def reply(p, b):
            time.sleep(.08)
            return 200, {}
        self.reply = reply
        changes = [{'operation': 'DELETE', 'type': 'Data', 'source': 'A.X', 'destination': 'B.X'}]
        self.assertFalse(self.error(lambda: self.client.plan_topology_update(changes, expected_revision=1), 'SDK_TIMEOUT').outcome_unknown)
        self.assertTrue(self.error(lambda: self.client.apply_topology_update(changes, expected_revision=1,
            plan_sha256='a' * 64, activation_id='active'), 'SDK_TIMEOUT').outcome_unknown)
        self.assertTrue(self.error(lambda: self.client.recover_topology_update('pending', action='finish'), 'SDK_TIMEOUT').outcome_unknown)
        self.assertEqual(len(self.calls), 5)

    def test_topology_stale_or_irreversible_result_is_not_retried(self):
        self.reply = lambda p, b: (409, {'code': 'RD438', 'details': {'decision': 'commit', 'operation': {'state': 'failed'}}})
        error = self.error(lambda: self.client.recover_topology_update('pending', action='abort'), 'RD438')
        self.assertFalse(error.outcome_unknown)
        self.assertEqual(error.details['decision'], 'commit')
        self.assertEqual(len(self.calls), 2)
        with self.assertRaises(ValueError):
            self.client.recover_topology_update('pending', action='force')
        self.assertEqual(len(self.calls), 2)

    def setUp(self):
        self.calls = []
        self.context = "current-one"
        self.reply = lambda operation, body: (200, [])
        self.truncate = False
        self.wrong_id = False
        owner = self

        class Handler(socketserver.BaseRequestHandler):
            def handle(self):
                if owner.protocol == "tcp":
                    stream = self.request.makefile("rb")
                    with stream:
                        size, = struct.unpack("!I", stream.read(4))
                        raw = stream.read(size)
                else:
                    raw, sender = self.request
                request = json.loads(raw)
                operation = "/".join(request["operation"])
                owner.calls.append((operation, request["body"], request))
                if operation == "session":
                    status, result = 200, {"context": owner.context}
                else:
                    status, result = owner.reply(operation, request["body"])
                if isinstance(result, bytes):
                    data = result
                else:
                    envelope = {"api": "apps-management/1", "schema_version": 1, "status": status, "ok": status < 300,
                                "request_id": "different" if owner.wrong_id else request["request_id"]}
                    envelope["result" if status < 300 else "error"] = result
                    data = json.dumps(envelope).encode()
                try:
                    if owner.protocol == "tcp":
                        self.request.sendall(struct.pack("!I", len(data)) + (data[:-8] if owner.truncate else data))
                    else:
                        sender.sendto(data[:-8] if owner.truncate else data, self.client_address)
                except OSError:
                    pass

        server_type = socketserver.ThreadingTCPServer if self.protocol == "tcp" else socketserver.ThreadingUDPServer
        self.server = server_type(("127.0.0.1", 0), Handler)
        if self.protocol == "udp":
            self.server.max_packet_size = 65535
        self.worker = threading.Thread(target=self.server.serve_forever, kwargs={"poll_interval": .02}, daemon=True)
        self.worker.start()
        self.client = ManagementClient(f"{self.protocol}://127.0.0.1:{self.server.server_address[1]}", timeout=1)

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        self.worker.join()

    def error(self, call, code):
        with self.assertRaises(ManagementError) as caught:call()
        self.assertEqual(caught.exception.code,code)
        self.assertTrue(caught.exception.request_id)
        return caught.exception
    def test_types_separate_from_instances_and_preserve_name(self):
        self.reply=lambda p,b:(200, [{"name":"sdk::源/Source"}] if p=="types" else {"name":"sdk::源/Source","interface":{"event_inputs":[]}})
        self.assertEqual(self.client.list_block_types(),[{"name":"sdk::源/Source"}])
        self.assertEqual(self.client.get_block_type("sdk::源/Source")["name"],"sdk::源/Source")
        self.assertEqual(self.calls[-1][0],"types/sdk::源/Source")
        self.assertFalse(any(path=="session" for path,body,headers in self.calls))
    def test_runtime_selector_is_bound_on_discovery_bootstrap_and_commands(self):
        client = ManagementClient(self.client.base_url, runtime_id="device-b")
        self.reply=lambda p,b:(200,[] if p=="runtimes" else {"completed":True})
        self.assertEqual(client.list_runtimes(), [])
        client.write_parameter("app.Source.IN", 42)
        self.assertEqual([row[0] for row in self.calls], ["runtimes", "session", "parameters/write"])
        self.assertTrue(all(row[2]["runtime_id"] == "device-b" for row in self.calls))
        for invalid in ("bad\r\nheader", "../device", "", 4):
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                ManagementClient(self.client.base_url, runtime_id=invalid)
    def test_simple_queries_and_scalar_parameter_read(self):
        self.reply=lambda p,b:(200,17 if p=="parameters/read" else {"state":"active"} if p=="status" else [{"name":"app.Source"}])
        self.assertIsInstance(self.client.list_instances(),list)
        self.assertIsInstance(self.client.get_connections(),list)
        self.assertEqual(self.client.get_status()["state"],"active")
        self.assertEqual(self.client.read_parameter("app.Source.IN"),17)
        self.assertEqual(self.calls[-1][1],{"reference":"app.Source.IN"})
    def test_mutations_without_internal_fields_or_kind(self):
        self.reply=lambda p,b:(200,{"completed":True})
        self.client.create_connection("app.Source.CNF","app.Sink.REQ")
        self.client.delete_connection("app.Source.Value","app.Sink.X")
        for p,b,h in self.calls[1:]:
            self.assertEqual(set(b),{"source","destination"})
            self.assertEqual(h["context"],self.context)
            fields = {"api", "operation", "request_id", "runtime_id", "context", "body"}
            if self.protocol == "udp":
                fields.add("sent_at")
            self.assertEqual(set(h), fields)
        self.assertEqual(len(self.calls),3)
    def test_write_and_event_remain_separate(self):
        self.reply=lambda p,b:(200,{"accepted":True} if p=="events/trigger" else {"completed":True})
        self.client.write_parameter("app.Source.IN",[1,2])
        self.assertEqual(self.calls[-1][1],{"reference":"app.Source.IN","value":[1,2]})
        self.assertTrue(self.client.trigger_event("app.Source.REQ")["accepted"])
        self.assertEqual(self.calls[-1][1],{"reference":"app.Source.REQ"})
        with self.assertRaises(TypeError):self.client.trigger_event("app.Source.REQ",payload=b"x")
    def test_function_block_lifecycle_uses_typed_instance_routes(self):
        self.reply=lambda p,b:(200,{"completed":True,"function_blocks":[{"Name":"app.FB","State":"STOPPED"}]})
        for action in ("create", "switch", "delete", "start", "stop", "kill", "reset"):
            self.assertTrue(getattr(self.client, action + "_function_block")("app.FB")["completed"])
            self.assertEqual(self.calls[-1][0], "function-blocks/" + action)
            self.assertEqual(self.calls[-1][1], {"reference":"app.FB"})

    def test_single_migration_request(self):
        self.reply = lambda p,b: (200, {"completed": True})
        self.assertTrue(self.client.migrate_function_block("app.A", "app.B")["completed"])
        self.assertEqual(self.calls[-1][:2], ("function-blocks/migrate", {"source":"app.A", "destination":"app.B"}))

    def test_unfinished_function_block_operation_has_unknown_outcome(self):
        self.reply=lambda p,b:(409,{"code":"RD_OPERATION_INCOMPLETE","message":"operation accepted but incomplete"})
        error = self.error(lambda: self.client.stop_function_block("app.FB"), "RD_OPERATION_INCOMPLETE")
        self.assertTrue(error.outcome_unknown)
        self.assertEqual(len(self.calls), 2)

    def test_no_current_application_and_type_query_still_available(self):
        self.context=None
        self.reply=lambda p,b:(200,[]) if p=="types" else (409,{"code":"MG_NO_CURRENT","message":"No running application"})
        self.assertEqual(self.client.list_block_types(),[])
        error=self.error(self.client.list_instances,"MG_NO_CURRENT")
        self.assertEqual(error.http_status,409)
    def test_multiple_candidates_refused(self):
        self.reply=lambda p,b:(409,{"code":"MG_MULTIPLE_CURRENT","details":{"candidates":["a","b"]}})
        self.assertEqual(self.error(self.client.get_status,"MG_MULTIPLE_CURRENT").details["candidates"],["a","b"])
    def test_revision_conflict_not_retried(self):
        self.reply=lambda p,b:(409,{"code":"RD721","message":"stale revision","details":{"Reason":"INVALID_STATE"}})
        error=self.error(lambda:self.client.delete_connection("a.CNF","b.REQ"),"RD721")
        self.assertEqual(error.details["Reason"],"INVALID_STATE")
        self.assertEqual(len(self.calls),2)
    def test_event_refusal_preserves_receipt(self):
        self.reply=lambda p,b:(409,{"code":"MG_EVENT_REJECTED","details":{"receipt":{"accepted":False,"Reason":"OVERFLOW"}}})
        error=self.error(lambda:self.client.trigger_event("a.REQ"),"MG_EVENT_REJECTED")
        self.assertFalse(error.details["receipt"]["accepted"])
    def test_nested_operation_failure_is_server_error(self):
        self.reply=lambda p,b:(409,{"code":"RD724","details":{"operation":{"state":"failed","operation_id":"op-one"}}})
        error=self.error(lambda:self.client.write_parameter("a.IN",2),"RD724")
        self.assertEqual(error.details["operation"]["operation_id"],"op-one")
    def test_session_change_never_refreshes_or_replays(self):
        self.client.list_instances();self.context="current-two"
        self.reply=lambda p,b:(409,{"code":"MG_SESSION_CHANGED","message":"Reconnect explicitly"})
        self.error(lambda:self.client.trigger_event("a.REQ"),"MG_SESSION_CHANGED")
        self.assertEqual(self.calls[-1][2]["context"],"current-one")
        self.assertEqual(sum(p=="session" for p,b,h in self.calls),1)
    def test_timeout_all_mutations_no_repeat(self):
        self.client.list_instances();self.client.timeout=.02
        def reply(p,b):time.sleep(.08);return 200,{"completed":True}
        self.reply=reply
        for call in (lambda:self.client.create_connection("a.CNF","b.REQ"),lambda:self.client.delete_connection("a.OUT","b.IN"),
                     lambda:self.client.write_parameter("a.IN",1),lambda:self.client.trigger_event("a.REQ")):
            self.assertTrue(self.error(call,"SDK_TIMEOUT").outcome_unknown)
        self.assertEqual(len(self.calls),6)
    def test_read_timeout_not_unknown_mutation(self):
        self.client.list_instances();self.client.timeout=.02
        def reply(p,b):time.sleep(.08);return 200,1
        self.reply=reply
        self.assertFalse(self.error(lambda:self.client.read_parameter("a.IN"),"SDK_TIMEOUT").outcome_unknown)
    def test_truncated_response_preserves_identity_and_never_replays(self):
        self.client.list_instances()
        self.reply=lambda p,b:(200,{"completed":True})
        self.truncate=True
        for call,mutating in ((lambda:self.client.create_connection("a.CNF","b.REQ"),True),
                              (lambda:self.client.delete_connection("a.OUT","b.IN"),True),
                              (lambda:self.client.write_parameter("a.IN",1),True),
                              (lambda:self.client.trigger_event("a.REQ"),True),
                              (lambda:self.client.read_parameter("a.IN"),False)):
            before=len(self.calls)
            error=self.error(call, "SDK_TRANSPORT" if self.protocol == "tcp" else "SDK_PROTOCOL")
            self.assertIsNone(error.status)
            self.assertEqual(error.request_id,self.calls[-1][2]["request_id"])
            self.assertEqual(error.outcome_unknown,mutating)
            self.assertEqual(len(self.calls),before+1)
        self.truncate=False
        self.assertTrue(self.client.write_parameter("a.IN",2)["completed"])
    def test_unmatched_error_cannot_confirm_rejection(self):
        self.client.list_instances()
        self.reply = lambda operation, body: (409, {"code": "RD721"})
        self.wrong_id = True
        error = self.error(lambda: self.client.trigger_event("a.REQ"), "SDK_PROTOCOL")
        self.assertTrue(error.outcome_unknown)
        self.assertEqual(error.request_id, self.calls[-1][2]["request_id"])
        self.assertEqual(len(self.calls), 3)

    def test_failed_connect_has_known_outcome(self):
        self.client.list_instances()
        with patch.object(socket.socket, "connect", side_effect=ConnectionRefusedError("closed")) as connect:
            error = self.error(lambda: self.client.trigger_event("a.REQ"), "SDK_TRANSPORT")
        self.assertFalse(error.outcome_unknown)
        connect.assert_called_once()
        self.assertEqual(len(self.calls), 2)

    def test_request_size_is_checked_before_network(self):
        limit = 60 * 1024 if self.protocol == "udp" else 2 * 1024 * 1024 + 8192
        error = self.error(lambda: self.client.write_parameter("a.IN", "x" * limit), "SDK_REQUEST_SIZE")
        self.assertFalse(error.outcome_unknown)
        self.assertEqual(self.calls, [])

    def test_foreign_runtime_envelope_and_bad_json_rejected(self):
        self.reply=lambda p,b:(200,b'{"api":"runtime-api/1","ok":true,"result":{}}')
        self.error(self.client.list_instances,"SDK_PROTOCOL")
        self.reply=lambda p,b:(200,b"not JSON")
        self.error(lambda:self.client.trigger_event("a.REQ"),"SDK_PROTOCOL")
    def test_argument_validation_before_sending(self):
        for timeout in (0,-1,True,float('nan')):
            with self.assertRaises(ValueError):ManagementClient(timeout=timeout)
        for endpoint in ("file:///etc/passwd", "http://127.0.0.1:8080", "udp://127.0.0.1:0",
                         "tcp://user@localhost", "udp://127.0.0.1:8081/path"):
            with self.assertRaises(ValueError):
                ManagementClient(endpoint)
        self.assertEqual(ManagementClient().transport, "tcp")
        with self.assertRaises(ValueError):self.client.write_parameter("a.IN",float('inf'))
        self.assertEqual(self.calls,[])
    def test_malformed_error_preserves_correlation(self):
        self.client.list_instances()
        self.reply = lambda operation, body: (500, {"code": 42})
        error = self.error(lambda: self.client.trigger_event("a.REQ"), "SDK_PROTOCOL")
        self.assertTrue(error.outcome_unknown)
        self.assertEqual(error.request_id, self.calls[-1][2]["request_id"])


class TcpProtocolTests(ProtocolTests, unittest.TestCase):
    pass


class UdpProtocolTests(ProtocolTests, unittest.TestCase):
    protocol = "udp"


if __name__ == "__main__":
    unittest.main()
