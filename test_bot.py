import os
from contextlib import ExitStack
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch


with tempfile.TemporaryDirectory() as temp:
    config = Path(temp, "config.env")
    config.write_text("TG_TOKEN=unused\nTG_CHAT_ID=0\nMY_LOGIN=me\n")
    with patch.dict(os.environ, {"MOST_TG_BOT_CONFIG": str(config), "PREFER_IPV4": "0"}):
        import bot


class ClaimTests(unittest.TestCase):
    def test_failed_live_scan_consumes_budget_and_preserves_retry(self):
        before = {n: {"assignee": None, "comments": 0} for n in ("1", "2")}
        after = {n: dict(v, comments=1) for n, v in before.items()}
        budget = [1]
        with patch.object(bot, "latest_claim_comment", return_value=bot.SCAN_ERROR) as scan:
            self.assertEqual(bot.diff_comments("org/repo", before, after, budget, {}), [])
        scan.assert_called_once_with("org/repo", "1")
        self.assertEqual(budget, [0])
        self.assertEqual(after, before)

    def test_live_scan_refreshes_body_claim_and_backfill_verdict(self):
        repo, num = "org/repo", "1"
        key = repo + "#" + num
        state = {"claim_checked": {key: 1}, "claim_released": {key: True}}
        old = {num: {"assignee": None, "comments": 0}}
        new = {num: {"assignee": None, "comments": 1, "body_claim": True}}
        with patch.object(bot, "latest_claim_comment", return_value=None):
            bot.diff_comments(repo, old, new, [1], state)
        self.assertEqual(bot.claim_state(repo, num, new[num], state), "taken")
        with patch.object(bot, "latest_claim_comment") as scan:
            bot.backfill_claims(repo, new, state, [1])
        scan.assert_not_called()

    def test_new_comment_free_scan_is_visible_in_commands(self):
        old = {"1": {"assignee": None, "comments": 0}}
        new = {"1": {"assignee": None, "comments": 1}}
        state = {}
        with patch.object(bot, "latest_claim_comment", return_value=None):
            bot.diff_comments("org/repo", old, new, [1], state)
        self.assertEqual(bot.claim_state("org/repo", "1", new["1"], state), "free")


class PollTests(unittest.TestCase):
    repo = "org/repo"

    def issue(self, n, comments=0):
        return {"number": n, "title": "Issue %s" % n, "user": {"login": "dev"},
                "labels": [], "comments": comments, "assignee": None}

    def poll(self, state, listings, scan):
        with ExitStack() as stack:
            for name, value in (("REPOS", [self.repo]), ("GH_TOKEN", "")):
                stack.enter_context(patch.object(bot, name, value))
            stack.enter_context(patch.object(bot, "quota_left", return_value=100))
            stack.enter_context(patch.object(bot, "load_state", return_value=state))
            save = stack.enter_context(patch.object(bot, "save_state"))
            stack.enter_context(patch.object(bot, "fetch_open", side_effect=listings))
            stack.enter_context(patch.object(bot, "latest_claim_comment", side_effect=scan))
            stack.enter_context(patch.object(bot, "check_pr", return_value=[]))
            stack.enter_context(patch.object(bot, "gh", side_effect=AssertionError("unexpected GitHub read")))
            stack.enter_context(patch.object(bot, "handle_commands", side_effect=KeyboardInterrupt))
            send = stack.enter_context(patch.object(bot, "say"))
            with self.assertRaises(KeyboardInterrupt):
                bot.main()
            save.assert_called_once_with(state)
            return "\n".join(call[0][0] for call in send.call_args_list)

    def test_retry_after_live_scan_failure_preserves_claim_alert(self):
        state = {"repos": {self.repo: bot.snapshot([self.issue(1)])}, "seen": [self.repo]}
        listing = ([self.issue(1, comments=1)], [], None)
        self.assertEqual(self.poll(state, [listing], [bot.SCAN_ERROR]), "")
        self.assertEqual(state["repos"][self.repo]["1"]["comments"], 0)
        events = self.poll(state, [listing], [("alice", "Claiming this")])
        self.assertIn("alice", events)
        self.assertEqual(self.poll(state, [listing], []), "")

    def test_two_partial_lists_keep_observed_items_and_auto_watch_own_pr(self):
        state = {"repos": {self.repo: bot.snapshot([self.issue(1), self.issue(2)])}, "seen": [self.repo]}
        pr = {"number": 7, "title": "My PR", "user": {"login": "me"}}
        first, second = ([self.issue(1)], [pr], None), ([self.issue(2), self.issue(3)], [], None)
        events = self.poll(state, [first, second], [None])
        self.assertEqual(set(state["repos"][self.repo]), {"1", "2", "3"})
        self.assertEqual(bot.watched_prs(state)[0], ["org/repo#7"])
        self.assertIn("Issue 3", events)
        self.assertNotIn("My PR", events)


class PullRequestTests(unittest.TestCase):
    repo = "org/repo"
    target = "org/repo#2"

    def setUp(self):
        self.state = {"prs": {self.repo: {"2": {"author": "me"}}}}
        self.pr = {"state": "open", "merged_at": None, "comments": 0, "review_comments": 0, "mergeable": True}
        self.review = {"state": "APPROVED", "user": {"login": "reviewer"}}
        self.reviews = [self.review.copy()]
        self.fail_pr = False
        self.fail_reviews = False
        mock = patch.object(bot, "gh", side_effect=self.github)
        mock.start()
        self.addCleanup(mock.stop)

    def github(self, path):
        if path == "/repos/org/repo/pulls/2":
            return (None, "HTTP 503") if self.fail_pr else (self.pr.copy(), None)
        if path.startswith("/repos/org/repo/pulls/2/reviews"):
            if self.fail_reviews:
                return None, "HTTP 503"
            page = int(path.split("page=")[-1]) if "&page=" in path else 1
            size = 100 if "per_page=100" in path else 30
            return self.reviews[(page - 1) * size: page * size], None
        raise AssertionError(path)

    def test_reviews_continue_past_the_first_page(self):
        self.reviews = [self.review] * 100
        self.assertEqual(bot.check_pr(self.state), [])
        self.reviews.append({"state": "CHANGES_REQUESTED", "user": {"login": "last-reviewer"}})
        events = bot.check_pr(self.state)
        self.assertEqual(len(events), 1)
        self.assertIn("last-reviewer", events[0])
        self.assertEqual(bot.check_pr(self.state), [])

    def test_review_after_failed_read_uses_last_successful_snapshot(self):
        self.assertEqual(bot.check_pr(self.state), [])
        self.fail_reviews = True
        self.assertEqual(bot.check_pr(self.state), [])
        self.fail_reviews = False
        self.reviews.append(self.review)
        self.assertEqual(len(bot.check_pr(self.state)), 1)
        self.assertEqual(bot.check_pr(self.state), [])

    def test_auto_target_survives_failed_final_read(self):
        self.assertEqual(bot.check_pr(self.state), [])
        self.state["prs"][self.repo] = {}
        self.fail_pr = True
        self.assertEqual(bot.check_pr(self.state), [])
        self.fail_pr = False
        self.pr.update(state="closed", merged_at="2026-10-01")
        self.assertEqual(len(bot.check_pr(self.state)), 1)
        self.assertEqual(bot.check_pr(self.state), [])
        self.assertNotIn(self.target, self.state["pr_watch"])

    def test_old_default_page_is_seeded_without_replaying_historic_reviews(self):
        self.reviews = [self.review] * 50
        self.state["pr_watch"] = {self.target: {"snap": {"state": "open", "merged": False,
            "comments": 0, "reviews": 30, "mergeable": True}}}
        self.assertEqual(bot.check_pr(self.state), [])
        self.reviews.append(self.review)
        self.assertEqual(len(bot.check_pr(self.state)), 1)

    def test_first_poll_seeds_existing_conflict(self):
        self.pr["mergeable"] = False
        self.assertEqual(bot.check_pr(self.state), [])
        self.assertEqual(bot.check_pr(self.state), [])


if __name__ == "__main__":
    unittest.main()
