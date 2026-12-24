"""Install an editable rule for future captures without scanning existing snapshots."""

import json
from uuid import NAMESPACE_URL, uuid5

from django.db import migrations


NAME = "🏷️ Tag-blocked-snapshots"
PK = uuid5(NAMESPACE_URL, f"https://archivebox.io/admin/rules/{NAME}")
# Match whole interstitial titles, allowing a site name after a separator.
# Matching a vendor name alone would also catch articles about that vendor.
TITLE = (
    r"^\s*(just a moment|attention required!?\s*\|\s*cloudflare|vercel security checkpoint|"
    r"checking your (browser( before accessing)?|connection)|verifying your browser|human verification|security (check( required)?|verification)|"
    r"checking if the site connection is secure|performing security verification|making sure you['’]re not a bot|are you (a )?human\??|bot verification|"
    r"(sorry, )?you have been blocked|the request could not be satisfied|"
    r"incapsula incident id(: [0-9-]+)?|sucuri website firewall|(datadome|aws waf) captcha|"
    r"please complete the security check|please enable (js|javascript) and disable any ad blocker|"
    r"enable javascript and cookies to continue|(please )?verify (that )?you('re| are) (a )?(human|real user)|"
    r"let['’]s confirm you are human|(bloomberg - )?are you a robot\??|captcha (check|challenge|required|delivery)|"
    r"robot check|pardon our interruption|access (denied|blocked|to this page has been denied)|"
    r"request (blocked|rejected)|blocked|forbidden|too many requests|service unavailable|bad gateway|"
    r"gateway time-?out|internal server error|(page |site |post |file )?not found|page (un|not )available|"
    r"error: doi not found|error (400 \(bad request\)|404 \(not found\))!!1?|"
    r"(http )?(error )?[45][0-9]{2}(:? ((page )?not found|forbidden|access denied|too many requests|internal server error))?|"
    r"log ?in|log into facebook|log in or sign up to view|sign in( to (continue|cern|your account)|"
    r" or create an account)?|authentication required|login required)[.…!]*(\s*$|\s+[|•・·–—-]\s+)"
)
# Chrome's Page loaded line records the final URL. Stop before query strings
# and fragments so a return URL cannot look like an authentication redirect.
AUTH = r"https?://[^?#\s]+/((log|sign)[-_]?in|signing|auth|authenticate|oauth2?|sso)([/;?#\s]|$)"
LOADED = r"(^|\n)Page loaded: " + AUTH
ERROR = r"^HTTP [45][0-9]{2}(:| |$)|net::ERR_HTTP_RESPONSE_CODE_FAILURE"

# A rendered title supersedes a longer bookmark or an earlier challenge title.
# Use terminal results only. CAPTCHA attempts and failed assets are inconclusive.
QUERY = (
    'headers__status__regex:"^[45][0-9]{2}$" OR\n'
    f"archiveresult__chrome__on_snapshot__30_chrome_navigate__failed__output_str__iregex:{json.dumps(ERROR)} OR\n"
    'archiveresult__chrome__on_snapshot__30_chrome_navigate__failed__output_json__status__iregex:"^[45][0-9]{2}$" OR\n'
    f"archiveresult__title__succeeded__output_str__iregex:{json.dumps(TITLE, ensure_ascii=False)} OR\n"
    '(~archiveresult__title__succeeded__output_str__iregex:".+" AND (\n'
    f"  title__iregex:{json.dumps(TITLE, ensure_ascii=False)} OR\n"
    '  archiveresult__chrome__on_snapshot__30_chrome_navigate__failed__output_str__iregex:"Current document did not settle during challenge" OR\n'
    '  archiveresult__chrome__on_snapshot__30_chrome_navigate__succeeded__output_str__iregex:"Cloudflare challenge unsolved"\n)) OR\n'
    f"(~url__iregex:{json.dumps('^' + AUTH)} AND\n"
    f"  archiveresult__chrome__on_snapshot__30_chrome_navigate__succeeded__process__stdout__iregex:{json.dumps(LOADED)})"
)

DEFAULTS = dict(
    ref="archivebox.core.models.Snapshot",
    signal="CAPTURE_COMPLETED",
    enabled=True,
    actions=[
        {"type": "search", "query": QUERY},
        {"type": "add_tags", "add_tags": "blocked"},
    ],
)


def create_rule(apps, schema_editor):
    rules = apps.get_model("api", "Rule").objects.using(schema_editor.connection.alias)
    # Upgrades and fresh installs both get this rule once. Respect renamed
    # fixtures and same-name rules here, and leave later deletions alone.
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
