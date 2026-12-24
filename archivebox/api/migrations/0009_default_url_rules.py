"""Install editable URL discovery rules once per collection."""

from uuid import NAMESPACE_URL, uuid5

from django.db import migrations


# Keep ad clicks and recommendations separate. A product reached through a
# recommendation may be the only link to it, even with no ads on the page.
RULES = {
    "GitHub-Actions-job-logs": r"^https?://github\.com/[^/?#]+/[^/?#]+/actions/runs/[0-9]+/job/[0-9]+\b",
    "GitHub-comparisons": r"^https?://github\.com/[^/?#]+/[^/?#]+/compare/[^?#]+\.\.\.[^?#]+",
    "Amazon-ads": r"^https?://(?:(?:www\.)?amazon\.com/sspa/click(?:[?#]|$)|aax-[\w-]+\.amazon\.com/x/c/|sponsored-ads\.amazon\.com/clk[/?])",
    "Amazon-recommendations": (
        r"^https?://(?:www\.)?amazon\.com/(?:[^/?#]+/)?(?:dp|gp/product)/[A-Z0-9]{10}"
        r"(?:/ref=(?:pd_|emc_)|(?:/ref=[^/?#]*)?/?\?(?:[^#]*&)?(?:pd_rd_[a-z]+|pf_rd_[a-z]+)=)"
    ),
    "citation-redirects": r"^https?://[^/?#]+/(?:servlet/linkout|action/getFTRLinkout)\?(?:[^#]*&)?[dD][oO][iI]=[^&#]+",
    "Google-Scholar-lookups": r"^https?://scholar\.google\.(?:com|co\.uk)/scholar_lookup\?(?:[^#]*&)?(?:doi|title|pmid)=[^&#]+",
}


def create_rules(apps, schema_editor, *, reverse=False):
    from archivebox.plugins.discovery import get_plugin_apps

    # Apply once to every collection. Only insert missing rules here, since
    # recreating them at startup would undo the owner's discovery settings.
    rules = apps.get_model("api", "Rule").objects.using(schema_editor.connection.alias)
    # Keep the original insert point so existing collections never regain a
    # deleted rule. Old bundles still need their frozen definitions above.
    exclusions = {key: value for app in get_plugin_apps().values() for key, value in getattr(app, "EXCLUSIONS", {}).items()}
    for label, fallback in RULES.items():
        pattern = exclusions.get(label, fallback)
        name = f"🚫 Exclude-{label}"
        pk = uuid5(NAMESPACE_URL, f"https://archivebox.io/admin/rules/{name}")
        defaults = dict(
            ref="archivebox.crawls.models.Crawl",
            signal="BEFORE_QUEUE",
            enabled=True,
            actions=[{"type": "config_overrides", "append": True, "config_overrides": {"DISCOVERED_URL_DENYLIST": pattern}}],
        )
        if reverse:
            # Preserve edits and unrelated rules that happen to share a name.
            rules.filter(
                pk=pk,
                name=name,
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
                **defaults,
            ).delete()
        elif not rules.filter(pk=pk).exists():
            rules.get_or_create(name=name, defaults={"pk": pk, **defaults})


def remove_defaults(apps, schema_editor):
    create_rules(apps, schema_editor, reverse=True)


class Migration(migrations.Migration):
    dependencies = [("api", "0008_default_snapshot_rules")]
    operations = [migrations.RunPython(create_rules, remove_defaults)]
