"""Install an editable rule for future captures without scanning existing snapshots."""

from uuid import NAMESPACE_URL, uuid5

from django.db import migrations


NAME = "🏷️ Tag-blocked-snapshots"
PK = uuid5(NAMESPACE_URL, f"https://archivebox.io/admin/rules/{NAME}")
CODE = r"""
TAG = "blocked"
AUTH_PATH = r"/(?:log[-_]?in|sign[-_]?in|signing|auth|authenticate|oauth2?|sso)(?:/|;|$)"

# Match whole page titles, allowing a site name after a separator.
# A normal article can mention Cloudflare or contain a CAPTCHA widget.
BLOCKED_TITLES = {
    "just a moment", "attention required! | cloudflare", "vercel security checkpoint",
    "checking your browser", "checking your connection", "verifying your browser",
    "human verification", "security check", "security check required", "bot verification",
    "making sure you're not a bot", "are you a human", "are you human", "are you a robot",
    "bloomberg - are you a robot", "let's confirm you are human", "robot check",
    "captcha check", "captcha challenge", "captcha required", "please complete the security check",
    "aws waf captcha", "datadome captcha", "captcha delivery", "sucuri website firewall",
    "please enable js and disable any ad blocker", "please enable javascript and disable any ad blocker",
    "enable javascript and cookies to continue", "pardon our interruption",
    "you have been blocked", "sorry, you have been blocked", "the request could not be satisfied",
    "access denied", "access blocked", "access to this page has been denied",
    "request blocked", "request rejected", "blocked", "forbidden", "too many requests",
    "service unavailable", "bad gateway", "gateway timeout", "internal server error",
    "not found", "page not found", "site not found", "post not found", "file not found",
    "page unavailable", "page not available", "error: doi not found",
    "login", "log in", "log into facebook", "log in or sign up to view", "sign in",
    "sign in to continue", "sign in to cern", "sign in to your account",
    "sign in or create an account", "authentication required", "login required",
}

import os
import re
import sys
from urllib.parse import urlsplit
from archivebox.config.django import setup_django

setup_django()
from archivebox.api.models import Rule
from archivebox.api.snapshot_rules import matching_snapshots
from archivebox.core.models import Snapshot, Tag


def blocked_title(title):
    full = title.strip().casefold().replace("’", "'").rstrip(".…!?")
    heading = re.split(r"\s+[|•・·–—-]\s+", full, maxsplit=1)[0].rstrip(".…!?")
    return (
        full in BLOCKED_TITLES or heading in BLOCKED_TITLES
        or re.fullmatch(r"(?:please )?verify (?:that )?you(?:'re| are) (?:a )?(?:human|real user)", heading)
        or re.fullmatch(r"incapsula incident id(?:: [0-9-]+)?", heading)
        or re.fullmatch(r"error (?:400 \(bad request\)|404 \(not found\))!!1?", heading)
        or re.fullmatch(r"(?:error )?[45][0-9]{2}(?::? (?:page not found|not found|forbidden|access denied|too many requests|internal server error))?", heading)
    )


def auth_page(url):
    return re.search(AUTH_PATH, urlsplit(url).path, re.I)


# The snapshot can be requeued or the rule disabled while Python starts.
rule = Rule.objects.filter(pk=os.environ["ARCHIVEBOX_RULE_ID"], enabled=True).first()
if not rule:
    sys.exit()
scope = Snapshot.objects.filter(pk=sys.argv[1]).select_related("crawl").defer("crawl__urls")
snapshot = matching_snapshots(rule, scope).first()
if not snapshot:
    sys.exit()

# The rendered title can supersede a longer bookmark or challenge title.
results = snapshot.archiveresult_set
title = results.filter(plugin="title", status="succeeded").exclude(output_str="").values_list("output_str", flat=True).first()
blocked = blocked_title(title or snapshot.title or "")

# Only inspect the settled main document. An asset can fail, or a CAPTCHA
# can fail and then clear. Even a solved CAPTCHA may leave a verification page.
nav = (
    results.filter(plugin="chrome", hook_name="on_Snapshot__30_chrome_navigate")
    .select_related("process").only("status", "output_str", "output_json", "process__stdout").first()
)
if nav and nav.status == "failed":
    status = nav.output_json.get("status") if isinstance(nav.output_json, dict) else None
    blocked = blocked or re.fullmatch(r"[45]\d\d", str(status)) or re.match(r"HTTP [45]\d\d\b", nav.output_str)
    blocked = blocked or "net::ERR_HTTP_RESPONSE_CODE_FAILURE" in nav.output_str
elif nav and nav.status == "succeeded":
    if not title and nav.output_str.endswith("(Cloudflare challenge unsolved)"):
        blocked = True
    # The final destination is logged after redirects and any retries.
    loaded = re.search(r"^Page loaded: (https?://\S+) \(HTTP ", nav.process.stdout, re.M) if nav.process else None
    if loaded and auth_page(loaded[1]) and not auth_page(snapshot.url):
        blocked = True

if blocked:
    tag, _ = Tag.get_or_create_by_name(TAG, defaults={"created_by_id": snapshot.crawl.created_by_id})
    snapshot.add_tag_ids([tag.pk])
    print("Tagged", TAG)
elif nav and nav.status == "succeeded" and snapshot.tags.filter(name__istartswith="retries=").exists():
    # Auto-retry copies the source tags. Clear only the successful retry's
    # inherited label, preserving the source and any explicit crawl tag.
    explicit = snapshot.crawl.parse_tag_names(snapshot.crawl.tags_str or "")
    if "retry" in explicit and TAG.casefold() not in {name.casefold() for name in explicit}:
        snapshot.remove_tag_ids(snapshot.tags.filter(name__iexact=TAG).values_list("pk", flat=True))
""".strip()

DEFAULTS = dict(
    ref="archivebox.core.models.Snapshot",
    signal="CAPTURE_COMPLETED",
    enabled=True,
    actions=[
        {
            "type": "search",
            "query": (
                "status:sealed AND (\n"
                "  title__present:true OR archiveresult__plugin__exact:title OR\n"
                "  archiveresult__hook_name__exact:on_Snapshot__30_chrome_navigate\n)"
            ),
            "periodic": False,
        },
        {"type": "python", "code": CODE},
    ],
)


def create_rule(apps, schema_editor):
    rules = apps.get_model("api", "Rule").objects.using(schema_editor.connection.alias)
    # Respect renamed fixtures and independent rules with the same display name.
    if not rules.filter(pk=PK).exists():
        rules.get_or_create(name=NAME, defaults={"pk": PK, **DEFAULTS})


def remove_rule(apps, schema_editor):
    rules = apps.get_model("api", "Rule").objects.using(schema_editor.connection.alias)
    # A rollback must preserve operator edits, delivery history and assigned tags.
    rules.filter(
        pk=PK,
        name=NAME,
        position=0,
        stop_processing=False,
        stop_on_failure=True,
        endpoint="",
        auth_token="",
        headers={},
        keep_last_response=False,
        num_uses_succeeded=0,
        num_uses_failed=0,
        last_response="",
        last_success=None,
        last_failure=None,
        folder_id=None,
        any_folder=False,
        relationship="",
        **DEFAULTS,
    ).delete()


class Migration(migrations.Migration):
    dependencies = [("api", "0009_default_url_rules")]
    operations = [migrations.RunPython(create_rule, remove_rule)]
