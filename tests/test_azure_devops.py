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

    def review_diagram(self, png=b"png", upload=None, **env):
        """The Architecture section on Azure DevOps for a small network change, with Claude off."""
        changes = [resource("azurerm_virtual_network.hub", {"name": "vnet-hub", "address_space": ["10.0.0.0/16"]}),
                   resource("azurerm_subnet.app", {"name": "snet-app", "virtual_network_name": "vnet-hub"})]
        upload = upload or mock.Mock(return_value="https://dev.azure.com/attachments/diagram.png")
        with mock.patch.dict(os.environ, env), mock.patch("provisionguard.diagram.to_png", return_value=png), \
                mock.patch.object(azure_devops, "upload_attachment", upload), mock.patch("sys.stderr"):
            return diagram_review({}, changes, lambda *_: None), upload

    def test_diagram_is_attached_as_a_picture(self):
        section, upload = self.review_diagram(PR_NUMBER="7", SYSTEM_ACCESSTOKEN="token", HEAD_SHA="abcdef123456")
        self.assertIn("![Architecture diagram](https://dev.azure.com/attachments/diagram.png)", section.body)
        self.assertNotIn("mermaid", section.body)
        self.assertIn("Drawn by ProvisionGuard from the plan", section.body)
        pr_id, name, data, token = upload.call_args.args
        self.assertEqual((pr_id, data, token), (7, b"png", "token"))
        self.assertRegex(name, r"^provisionguard-diagram-abcdef12-\d+\.png$")

    def test_no_picture_no_section(self):
        for png, upload, env in ((b"png", None, {"PR_NUMBER": "$(System.PullRequest.PullRequestId)"}),  # not a PR
                                 (None, None, {"PR_NUMBER": "7", "SYSTEM_ACCESSTOKEN": "t"}),  # no Graphviz
                                 (b"png", mock.Mock(side_effect=OSError("403")),
                                  {"PR_NUMBER": "7", "SYSTEM_ACCESSTOKEN": "t"})):  # upload refused
            self.assertEqual(self.review_diagram(png, upload, **env)[0].body, "")

    def test_attachment_upload(self):
        response = mock.MagicMock()
        response.__enter__.return_value.read.return_value = b'{"url": "https://dev.azure.com/a/b.png"}'
        with mock.patch("urllib.request.urlopen", return_value=response) as urlopen:
            url = azure_devops.upload_attachment(7, "a b.png", b"\x89PNG", "token")
        request = urlopen.call_args.args[0]
        self.assertEqual(url, "https://dev.azure.com/a/b.png")
        self.assertEqual(request.full_url, "https://dev.azure.com/my-org/Landing%20Zone/_apis/git/repositories/"
                                           "repo-id/pullRequests/7/attachments/a%20b.png?api-version=7.1")
        self.assertEqual((request.method, request.data), ("POST", b"\x89PNG"))
        self.assertEqual(request.get_header("Content-type"), "application/octet-stream")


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
