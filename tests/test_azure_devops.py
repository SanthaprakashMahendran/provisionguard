import os
import unittest
from unittest import mock

from provisionguard import azure_devops, main
from provisionguard.diagram import diagram_review
from provisionguard.github_comment import MARKER
from provisionguard.report import FAIL, OK, WARN, Section, verdict
from provisionguard.scanners import SecurityFinding
from provisionguard.security import _location
from tests.test_azure import resource

ENV = {"TF_BUILD": "True", "SYSTEM_COLLECTIONURI": "https://dev.azure.com/my-org/", "SYSTEM_TEAMPROJECT": "Landing Zone",
       "BUILD_REPOSITORY_ID": "repo-id", "BUILD_REPOSITORY_NAME": "infra repo"}
THREADS = "https://dev.azure.com/my-org/Landing%20Zone/_apis/git/repositories/repo-id/pullRequests/7/threads"


def comment(cid, content, deleted=False):
    return {"id": cid, "content": content, "isDeleted": deleted}


class CommentTest(unittest.TestCase):
    def post(self, threads, body="review"):
        """Post to a pull request with these threads; returns the calls made and the link."""
        with mock.patch.dict(os.environ, ENV, clear=True), \
                mock.patch.object(azure_devops, "_request", side_effect=[{"value": threads}, {}]) as request:
            url = azure_devops.upsert_comment(7, body, "token")
        return [c.args for c in request.call_args_list], url

    def test_first_run_creates_a_thread(self):
        threads = [{"id": 1, "comments": [comment(1, "please rename this"), {"id": 2}]}, {"id": 2, "comments": None}]
        calls, url = self.post(threads)
        method, target, _, body = calls[1]
        self.assertEqual((method, target), ("POST", THREADS + "?api-version=7.1"))
        self.assertEqual(body["comments"][0]["content"], f"{MARKER}\nreview")
        self.assertEqual(url, "https://dev.azure.com/my-org/Landing%20Zone/_git/infra%20repo/pullrequest/7")

    def test_next_run_updates_the_same_comment(self):
        calls, _ = self.post([{"id": 1, "comments": [comment(1, "hello")]},
                              {"id": 9, "comments": [comment(3, f"{MARKER}\nold"), comment(4, "thanks")]}])
        self.assertEqual(calls[1], ("PATCH", THREADS + "/9/comments/3?api-version=7.1", "token",
                                    {"content": f"{MARKER}\nreview"}))

    def test_deleted_review_is_posted_again(self):
        for threads in ([{"id": 9, "comments": [comment(3, MARKER, deleted=True)]}],
                        [{"id": 9, "isDeleted": True, "comments": [comment(3, MARKER)]}]):
            self.assertEqual(self.post(threads)[0][1][0], "POST")

    def test_long_review_is_truncated(self):
        content = self.post([], "x" * 200_000)[0][1][3]["comments"][0]["content"]
        self.assertLess(len(content), 150_000)
        self.assertIn("truncated", content)


@mock.patch.dict(os.environ, ENV, clear=True)
class RenderingTest(unittest.TestCase):
    def test_verdict_without_github_alerts(self):
        self.assertEqual(verdict([Section("A", "x", FAIL, "s", ["a"])]), "> 🔴 **Not ready to merge:** a")
        self.assertEqual(verdict([Section("A", "x", WARN, "s", ["a"])]), "> 🟡 **Review before merging:** a")
        self.assertEqual(verdict([Section("A", "x", OK, "s")]), "> 🟢 **Looks good:** no blocking issues found.")

    def test_finding_links_to_the_code(self):
        finding = SecurityFinding("CKV_AZURE_9", "RDP", "azurerm_network_security_group.x", "infra/network.tf", (3, 8))
        with mock.patch.dict(os.environ, {"HEAD_SHA": "abc123"}):
            self.assertEqual(_location(finding), "[network.tf:3](https://dev.azure.com/my-org/Landing%20Zone/_git/"
                             "infra%20repo?path=/infra/network.tf&version=GCabc123&_a=contents"
                             "&line=3&lineEnd=9&lineStartColumn=1&lineEndColumn=1)")

    def test_no_diagram(self):
        ask = mock.Mock()
        changes = [resource(f"azurerm_subnet.s{i}") for i in range(12)]
        self.assertEqual(diagram_review({}, changes, ask).body, "")
        ask.assert_not_called()


class MainTest(unittest.TestCase):
    def test_posts_to_azure_devops_and_sets_the_verdict(self):
        env = dict(ENV, PR_NUMBER="7", SYSTEM_ACCESSTOKEN="token")
        with mock.patch.dict(os.environ, env, clear=True), \
                mock.patch("sys.argv", ["provisionguard", "--plan", "plan.json"]), \
                mock.patch.object(main, "load_plan"), \
                mock.patch.object(main, "build_review", return_value=("the review", "caution")), \
                mock.patch.object(main, "upsert_comment") as github, \
                mock.patch.object(azure_devops, "upsert_comment", return_value="url") as azure, \
                mock.patch("builtins.print") as printed:
            self.assertEqual(main.main(), 0)
        github.assert_not_called()
        azure.assert_called_once_with(7, "the review", "token")
        printed.assert_any_call("##vso[task.setvariable variable=ProvisionGuardVerdict]caution")


if __name__ == "__main__":
    unittest.main()
