"""Plugin templates select only their needed stored result manifests."""

from archivebox.tests import profile_stats, require
import pytest
from django.db import connection
from django.db.models import Prefetch, prefetch_related_objects
from django.template import Context, Template
from django.test.utils import CaptureQueriesContext
from django.utils.html import escapejs
from html.parser import HTMLParser
from urllib.parse import parse_qs, urlsplit

from archivebox.core.models import ArchiveResult

pytestmark = pytest.mark.django_db


def test_manifest_sources_preserves_escaped_paths_and_capture_order(snapshot):
    paths = ["all/a'b</script>.png", "all/雪.png"]
    result = ArchiveResult.objects.create(
        snapshot=snapshot,
        plugin="responses",
        output_files={path: {"mimetype": "image/png", "root_relative": True, "size": 123} for path in paths},
    )
    other = ArchiveResult.objects.create(snapshot=snapshot, plugin="git", output_files={"skip": {}})
    context = Context({"captures": [result, other]})
    sources = Template("{% load core_tags %}{% manifest_sources captures 'responses,wget' %}").render(context)
    assert sources == "".join(f"{{path:'{escapejs(path)}',plugin:'responses',root:true,mime:'image/png',size:123}}," for path in paths)
    assert "</script>" not in sources


@pytest.mark.parametrize("plugin", ["dom", "wget", "singlefile", "readability", "defuddle"])
@pytest.mark.parametrize("static", [False, True])
def test_only_scriptless_live_cards_select_passive_thumbnail(snapshot, plugin, static):
    from archivebox.core.templatetags.core_tags import render_plugin_card_document

    result = ArchiveResult.objects.create(
        snapshot=snapshot,
        plugin=plugin,
        status="succeeded",
        output_str=f"{plugin}/output.html",
        output_files={"output.html": {"size": 12, "mimetype": "text/html"}},
    )
    rendered = render_plugin_card_document(Context({"STATIC_EXPORT": static, "STATIC_EXPORT_DIR": str(snapshot.output_dir)}), result)
    frames = []

    class Frames(HTMLParser):
        def handle_starttag(self, tag, attrs):
            if tag == "iframe":
                attrs = dict(attrs)
                if "srcdoc" in attrs:
                    Frames().feed(require(attrs["srcdoc"]))
                else:
                    frames.append(attrs)

    Frames().feed(rendered)
    assert len(frames) == 1
    frame = frames[0]
    passive = plugin in {"dom", "wget", "singlefile"}
    assert frame["sandbox"] == ("allow-same-origin" if passive else "allow-scripts allow-same-origin")
    assert (parse_qs(urlsplit(frame["src"]).query).get("preview") == ["thumbnail"]) == (passive and not static)


@pytest.mark.parametrize("prefetched", [False, True])
def test_snapshot_results_reuses_selected_manifests_across_template_loops(snapshot, prefetched):
    for plugin in ("responses", "liteparse", "git", "wget", "archivewebpage", "singlefile"):
        ArchiveResult.objects.create(
            snapshot=snapshot,
            plugin=plugin,
            output_files={f"{plugin}/asset-{index}.html": {"size": index, "mimetype": "text/html"} for index in range(128)},
        )
    if prefetched:
        prefetch_related_objects([snapshot], Prefetch("archiveresult_set", queryset=ArchiveResult.objects.with_files()))
    card = Template(
        "{% load core_tags %}"
        "{% snapshot_results snapshot 'responses, liteparse' as captures %}"
        "{% for capture in captures %}{{ capture.plugin }}:{{ capture.output_files|length }};{% endfor %}"
        "|{% for capture in captures %}{{ capture.plugin }};{% endfor %}",
    )
    with CaptureQueriesContext(connection) as queries:
        rendered = card.render(Context({"snapshot": snapshot}))
    first, second = rendered.split("|")
    assert set(first.strip(";").split(";")) == {"responses:128", "liteparse:128"}
    assert set(second.strip(";").split(";")) == {"responses", "liteparse"}
    assert len(queries) == (0 if prefetched else 1), [query["sql"] for query in queries]
    if not prefetched:
        selected_columns = queries[0]["sql"].split(" FROM ")[0]
        assert "link.metadata" in selected_columns
        assert '"output_str"' not in selected_columns
        assert '"config"' not in selected_columns
        assert '"status"' not in selected_columns
        ArchiveResult.objects.filter(snapshot=snapshot, plugin="responses").update(output_files={})
        assert "responses:0;" in card.render(Context({"snapshot": snapshot}))


@pytest.mark.parametrize("prefetched", [False, True])
def test_snapshot_detail_link_uses_primary_output_from_manifest_selection(snapshot, prefetched):
    ArchiveResult.objects.create(
        snapshot=snapshot,
        plugin="git",
        status="succeeded",
        output_str="git/repository.zip",
        output_files={
            "README.md": {"size": 127, "mimetype": "text/markdown"},
            "repository.zip": {"size": 4096, "mimetype": "application/zip"},
        },
    )
    if prefetched:
        prefetch_related_objects([snapshot], Prefetch("archiveresult_set", queryset=ArchiveResult.objects.with_files()))
    card = Template(
        "{% load core_tags %}{% snapshot_results snapshot 'git' as repos %}"
        "{% for repo in repos %}{% snapshot_detail_url snapshot repo %}{% endfor %}",
    )
    with CaptureQueriesContext(connection) as queries:
        link = card.render(Context({"snapshot": snapshot}))
    assert link.endswith("?header=collapsed#git/repository.zip")
    result_queries = [query["sql"] for query in queries if ArchiveResult._meta.db_table in query["sql"]]
    assert len(result_queries) == (0 if prefetched else 2), result_queries


def test_snapshot_results_empty_selection_does_not_load_unrelated_results(snapshot):
    ArchiveResult.objects.create(snapshot=snapshot, plugin="responses", output_files={"all/example.png": {"size": 12}})
    card = Template("{% load core_tags %}{% snapshot_results snapshot '' as captures %}{{ captures|length }}")
    with CaptureQueriesContext(connection) as queries:
        rendered = card.render(Context({"snapshot": snapshot}))
    assert rendered == "0"
    assert len(queries) == 0


@pytest.mark.parametrize("plugin", ["responses", "liteparse", "git"])
def test_plugin_cards_query_only_their_source_manifests(snapshot, plugin):
    from archivebox.core.templatetags.core_tags import render_plugin_card_document

    results = {}
    for name in ("responses", "staticfile", "wget", "liteparse", "papersdl", "git", "dom", "singlefile", "archivewebpage"):
        results[name] = ArchiveResult.objects.create(
            snapshot=snapshot,
            plugin=name,
            status="succeeded",
            output_str="index.html",
            output_files={
                f"{name}/asset-{index}.html": {"size": index, "mimetype": "text/html", "root_relative": True} for index in range(128)
            },
        )
    with CaptureQueriesContext(connection) as queries:
        rendered = render_plugin_card_document(Context({}), results[plugin])
    manifest_queries = [
        query["sql"] for query in queries if '"core_archiveresult"' in query["sql"] and "storage_archiveresultfile" in query["sql"]
    ]
    assert len(manifest_queries) == 1, manifest_queries
    assert '"plugin" IN (' in manifest_queries[0]
    columns = manifest_queries[0].split(" FROM ")[0]
    assert '"output_str"' not in columns
    assert escapejs("archivewebpage/asset-") not in rendered
    assert escapejs("wget/asset-127.html") in rendered


def test_plugin_card_reuses_compilation_but_renders_live_values(snapshot):
    from archivebox.core.templatetags.core_tags import _compiled_plugin_template, render_plugin_card_document

    first = ArchiveResult.objects.create(snapshot=snapshot, plugin="screenshot", status="succeeded", output_str="first.png")
    before = render_plugin_card_document(Context({}), first)
    first.output_str = "second.png"
    first.save(update_fields=["output_str"])
    second = ArchiveResult.objects.get(pk=first.pk)

    hits = _compiled_plugin_template.cache_info().hits
    after = render_plugin_card_document(Context({}), second)
    assert "first.png" in before and "first.png" not in after
    assert "second.png" in after and "second.png" not in before
    assert _compiled_plugin_template.cache_info().hits > hits


def test_full_repository_preview_normalizes_manifest_once_per_render(snapshot, client):
    import cProfile

    from abx_dl.output_files import OutputManifest
    from archivebox.core.routes_util import get_snapshot_host
    from archivebox.machine.models import Machine

    machine = Machine.current()
    machine.config = {**machine.config, "BASE_URL": "http://archivebox.localhost"}
    machine.save(update_fields=["config"])
    snapshot.permissions = "public"
    snapshot.save(update_fields=["permissions"])
    repo = snapshot.output_dir / "git"
    repo.mkdir(parents=True)
    (repo / "README.md").write_text("# Captured repository\n")
    for index in range(64):
        (repo / f"module-{index:03d}.txt").write_text(f"Archived module {index}\n")
    result = ArchiveResult.objects.create(
        snapshot=snapshot,
        plugin="git",
        status="succeeded",
        output_str="README.md",
        output_files=OutputManifest.scan(repo).as_mapping(),
    )
    host = get_snapshot_host(str(snapshot.id))
    profile = cProfile.Profile()
    with profile:
        response = client.get("/git/README.md?preview=1", HTTP_HOST=host)
    assert response.status_code == 200
    assert escapejs("module-063.txt") in response.content.decode()
    normalizations = sum(
        values[1]
        for (filename, _line, function), values in profile_stats(profile).items()
        if filename.endswith("core/models.py") and function == "_normalize_output_files"
    )
    # Replay selection reuses canonical metadata; only the template normalizes
    # its manifest. Building each file URL must not revalidate all other files.
    assert normalizations == 1, normalizations

    (repo / "replacement.txt").write_text("New capture bytes\n")
    result.output_files = {"README.md": {"size": 22}, "replacement.txt": {"size": 18}}
    result.save(update_fields=["output_files"])
    updated = client.get("/git/README.md?preview=1", HTTP_HOST=host)
    assert updated.status_code == 200
    assert "replacement.txt" in updated.content.decode()
    assert escapejs("module-063.txt") not in updated.content.decode()
