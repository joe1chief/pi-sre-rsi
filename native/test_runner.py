import io
import json
import sys
import unittest
from types import SimpleNamespace
from unittest.mock import patch

import runner


class InterfaceTests(unittest.TestCase):
    def test_target_mismatch_rejected_before_kubectl(self):
        with patch.dict("os.environ", {"HOME": "/", "KUBECONFIG": "/not-allowed"}):
            with (
                patch("runner.kubectl") as kubectl,
                self.assertRaisesRegex(RuntimeError, "wrong environment"),
            ):
                runner.check_target("a")
            kubectl.assert_not_called()

    def test_tools_do_not_allow_shell_or_sibling_namespace(self):
        ns = "test-hotel-reservation"
        for name, args in [
            ("get_logs", {"namespace": "kube-system", "service": "apiserver"}),
            ("get_logs", {"namespace": "default", "service": "other-job"}),
            ("get_logs", {"namespace": ns, "service": "foo;exit"}),
            ("exec_shell", {"command": "pwd"}),
            ("list_resources", {"namespace": ns, "resource": "secrets"}),
        ]:
            self.assertTrue(runner.read_tool(None, ns, name, args).startswith("Error:"))

    def test_redaction(self):
        obs = 'Authorization: Bearer dummy1\n"password": "dummy2"\nhttp://usr:dummy3@inner'
        self.assertNotIn("dummy", runner.scrub(obs))

    def test_transact_no_score_before_submit(self):
        runner.check_target("a")
        sys.path.insert(0, str(runner.SOURCE))
        from aiopslab.orchestrator.actions.detection import DetectionActions
        from aiopslab.session import Session

        ns = "test-hotel-reservation"
        submit = {"name": "submit", "arguments": {"has_anomaly": "No"}}
        read = {"name": "list_resources", "arguments": {"namespace": ns, "resource": "pods"}}
        stdin = io.StringIO("".join(json.dumps(r) + "\n" for r in (submit, read, submit)))
        obj = SimpleNamespace(
            get_task_description=lambda: "test",
            perform_action=lambda name, value: getattr(DetectionActions(), name)(value),
        )
        output = []
        session = Session()
        with patch("sys.stdin", stdin), patch("runner.inspect_services", return_value="test-pod"):
            self.assertEqual(runner.transact(obj, session, ns, lambda **msg: output.append(msg)), 3)
        self.assertEqual([e["type"] for e in output], ["ready", "result", "result"])
        self.assertTrue(output[1]["is_error"])
        self.assertFalse(output[2]["is_error"])
        self.assertNotIn("scores", json.dumps(output))
        self.assertEqual(session.solution, "No")

    def test_cleanup_failure_is_reported(self):
        data = {"namespace": "test-hotel-reservation"}
        with patch("runner.kubectl", side_effect=RuntimeError("failed resource removal")):
            runner.clean(None, False, data)
        self.assertFalse(data["cleanup"])
        self.assertEqual(len(data["cleanup_errors"]), 2)


if __name__ == "__main__":
    unittest.main()
