"""Tag admin UI and API tests."""

from archivebox.tests import require
import pytest
from django.urls import reverse

from archivebox.tests.conftest import ADMIN_TEST_HOST

pytestmark = pytest.mark.django_db


def test_tag_admin_changelist_routes_search_into_native_actions(admin_client):
    response = admin_client.get(reverse("admin:core_tag_changelist"), {"q": "releasecandidate"}, HTTP_HOST=ADMIN_TEST_HOST)

    assert response.status_code == 200
    assert b'id="searchbar"' in response.content
    assert b'id="tag_list_create_input"' in response.content
    assert reverse("admin:core_tag_add").encode() not in response.content
    assert b'id="changelist-form"' in response.content
    assert b'id="tag-live-search"' not in response.content
    changelist = response.context["cl"]
    assert changelist.query == "releasecandidate"
    assert changelist.list_display[0] == "action_checkbox"
    actions = changelist.model_admin.get_actions(response.wsgi_request)
    assert {"delete_selected", "delete_tagged_snapshots", "resnapshot_snapshot", "move_to_folder"} <= actions.keys()
    assert changelist.result_count == 0
    assert "releasecandidate" in str(changelist.get_queryset(response.wsgi_request).query)


def test_tag_admin_add_view_renders_similar_tag_reference(admin_client):
    response = admin_client.get(reverse("admin:core_tag_add"), HTTP_HOST=ADMIN_TEST_HOST)

    assert response.status_code == 200
    assert b"Similar Tags" in response.content
    assert b'data-tag-name-input="1"' in response.content


def test_tag_admin_reuses_snapshot_controls_without_tags(admin_client):
    from django.template.loader import render_to_string

    response = admin_client.get(reverse("admin:core_tag_changelist"), {"q": "releasecandidate"}, HTTP_HOST=ADMIN_TEST_HOST)
    controls = render_to_string("admin/actions.html", response.context_data, request=response.wsgi_request)
    assert controls.count('class="action-rearchive-select"') == 1
    assert controls.count('data-share-bulk="set_snapshot_permissions"') == 1
    assert controls.count('class="action-folder-select"') == 1
    assert controls.count('name="select_across"') == 1
    assert controls.count('name="action"') == 1
    assert 'aria-label="Tag actions"' in controls
    assert 'aria-label="Snapshot actions"' in controls
    assert 'data-admin-action="delete_selected"' in controls
    assert 'data-admin-action="delete_tagged_snapshots"' in controls


def test_tagged_snapshot_actions_respect_no_matches_and_permissions(admin_client, client, django_user_model):
    from django.contrib.auth.models import Permission
    from django.contrib.messages import get_messages

    url = reverse("admin:core_tag_changelist") + "?q=releasecandidate"
    missing = "2147483647"
    for across in ("0", "1"):
        response = admin_client.post(
            url,
            {"action": "resnapshot_snapshot", "_selected_action": missing, "select_across": across, "index": "0"},
            HTTP_HOST=ADMIN_TEST_HOST,
        )
        assert response.status_code == 302
        assert any("No snapshots match the selected tags" in str(message) for message in get_messages(response.wsgi_request))
    user = django_user_model.objects.create_user(username="tag-viewer", is_staff=True)
    user.user_permissions.add(*Permission.objects.filter(codename__in=["view_tag", "view_snapshot"]))
    client.force_login(user)
    response = client.get(url, HTTP_HOST=ADMIN_TEST_HOST)
    assert response.status_code == 200
    assert response.context["cl"].model_admin.get_actions(response.wsgi_request) == {}
    assert b'id="tag_list_create_input"' not in response.content


def test_tagged_snapshot_delete_confirmation_binds_tag_selection(admin_user, rf, snapshot):
    from django.core import signing

    from archivebox.core.admin_site import archivebox_admin
    from archivebox.core.models import Snapshot

    path = reverse("admin:core_tag_changelist") + "?q=releasecandidate"
    snapshots = Snapshot.objects.filter(pk=snapshot.pk)
    from archivebox.core.admin_snapshots import SnapshotAdmin

    model_admin = archivebox_admin._registry[Snapshot]
    assert isinstance(model_admin, SnapshotAdmin)
    args = {"confirmation_action": "delete_tagged_snapshots", "confirmation_selected": ["123"], "confirmation_across": False}
    request = rf.post(path)
    request.user = admin_user
    confirmation = model_admin.delete_selected(request, snapshots, **args)
    assert confirmation.status_code == 200
    selection = confirmation.context_data["selection"]
    payload = signing.loads(selection, salt="archivebox.snapshot-delete-selection")
    assert payload["scope"] == path and payload["ids"] == [str(snapshot.pk)]
    assert payload["source_selection"] == {"ids": ["123"], "across": False}
    request = rf.post(path, {"post": "yes", "selection": selection})
    request.user = admin_user
    for altered in ({"confirmation_selected": ["456"]}, {"confirmation_across": True}):
        assert model_admin.delete_selected(request, snapshots, **{**args, **altered}).status_code == 400
    snapshot.refresh_from_db()
    assert snapshot.status != Snapshot.DELETING_STATE


@pytest.mark.django_db(transaction=True)
def test_tag_list_inline_create_and_native_actions_in_browser(live_server, admin_user, browser_runtime):
    from playwright.sync_api import expect, sync_playwright

    from archivebox.core.models import Tag
    from archivebox.machine.models import Machine

    machine = Machine.current()
    assert machine.config is not None
    machine.config.update(BASE_URL=live_server.url, SERVER_SECURITY_MODE="safe-onedomain-nojsreplay")
    machine.save(update_fields=["config"])
    Tag.objects.create(name="fixture existing")
    Tag.objects.create(name="fixture scoped")
    url = live_server.url + reverse("admin:core_tag_changelist")
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(executable_path=str(browser_runtime["chrome_binary"]), args=browser_runtime["chrome_args"])
        page = browser.new_page(viewport={"width": 1366, "height": 900})
        page.goto(f"{live_server.url}/admin/login/?next={reverse('admin:core_tag_changelist')}")
        page.get_by_label("Username:", exact=True).fill(admin_user.username)
        page.get_by_label("Password:", exact=True).fill("testpassword")
        page.get_by_role("button", name="Log in", exact=True).click()
        field = page.get_by_role("combobox", name="Add tag", exact=True)
        expect(field).to_be_visible()
        search = page.get_by_role("textbox", name="Search", exact=True)
        left, right = field.bounding_box(), search.bounding_box()
        assert left is not None
        assert right is not None
        assert right["x"] + right["width"] < left["x"]
        assert abs(left["y"] + left["height"] / 2 - right["y"] - right["height"] / 2) <= 3
        page.set_viewport_size({"width": 390, "height": 844})

        def check_mobile_layout(*, selected=False):
            # Reuse the snapshot list's inset controls and edge-to-edge results.
            filters = require(page.locator(".action-count-toggle").bounding_box())
            expect(page.locator("#changelist-toolbar-filter-toggle")).to_be_hidden()
            search_box = require(page.locator(".search-input-wrap").bounding_box())
            assert filters["x"] == 6
            assert filters["x"] + filters["width"] < search_box["x"]
            assert search_box["height"] == filters["height"] == 32
            assert filters["y"] == search_box["y"]
            if selected:
                expect(field).to_be_hidden()
            else:
                create = require(field.bounding_box())
                assert create["x"] > search_box["x"] + search_box["width"]
                assert create["y"] == search_box["y"] and create["height"] == 32
                assert create["x"] + create["width"] == 384
            table = page.locator(".results").bounding_box()
            assert table is not None
            assert table["x"] == 0 and table["width"] == 390

        check_mobile_layout()
        expect(page.locator("td.field-num_snapshots a").first).to_have_text("0")
        expect(page.locator(".tag-list-create .tag-editor-container")).to_have_css("border-width", "0px")
        page.set_viewport_size({"width": 1366, "height": 900})
        page.locator("#result_list tbody input.action-select").first.check()
        groups = page.locator(".tag-list-action-group")
        expect(groups).to_have_count(2)
        expect(groups.first.get_by_role("button", name="Delete Tags", exact=True)).to_be_visible()
        expect(groups.last.get_by_role("button", name="Delete Snapshots", exact=True)).to_be_visible()
        expect(groups.last.get_by_role("combobox", name="Move to folder", exact=True)).to_have_count(1)
        expect(groups.last.get_by_role("combobox", name="Re-Archive", exact=True)).to_have_count(1)
        expect(page.locator("#changelist-form .actions-tags")).to_have_count(0)
        centers = groups.evaluate_all("""groups => groups.flatMap(g =>
            [...g.children].map(el => {
                const r = el.getBoundingClientRect();
                return r.y + r.height / 2;
            }))""")
        assert max(centers) - min(centers) <= 3
        page.set_viewport_size({"width": 390, "height": 844})
        check_mobile_layout(selected=True)
        mobile_controls = page.locator(".tag-list-action-group .button").evaluate_all("""buttons =>
            buttons.map(el => {const r = el.getBoundingClientRect();return [r.left, r.right, r.height, innerWidth];})""")
        assert all(0 <= x < end <= width and height >= 44 for x, end, height, width in mobile_controls)
        for i, (left, right, _, width) in enumerate(mobile_controls):
            assert abs(left - i * width / len(mobile_controls)) < 1
            assert abs(right - (i + 1) * width / len(mobile_controls)) < 1
        icons = page.locator(".tag-list-action-group .button .admin-action-icon").evaluate_all("""icons =>
            icons.map(icon => {const r = icon.getBoundingClientRect(); return [r.y + r.height / 2, r.width];})""")
        assert len(icons) == len(mobile_controls) == 6
        assert all(width > 0 and abs(y - icons[0][0]) <= 1 for y, width in icons)
        rows = page.locator("#result_list tbody input.action-select")
        rows.nth(1).check()
        page.get_by_role("button", name="Merge Tags", exact=True).click()
        merge = page.locator("[data-tag-merge-input]:visible")
        expect(merge).to_be_focused()
        for control in page.locator(".tag-list-action-group .button:visible").all():
            box = require(control.bounding_box())
            assert box["width"] >= 44 and box["y"] + box["height"] <= require(merge.bounding_box())["y"]
        merge.press("Escape")
        expect(merge).to_have_count(0)
        # Landscape has room for all six icons, but the merge input needs
        # more space than the button that opened it.
        page.set_viewport_size({"width": 600, "height": 390})
        opener = page.locator("[data-tag-merge-open]")
        search = require(page.locator("#searchbar").bounding_box())
        assert abs(require(opener.bounding_box())["y"] - search["y"]) < 2
        opener.click()
        expect(merge).to_be_focused()
        assert require(merge.bounding_box())["width"] > 150
        merge.press("Escape")
        page.set_viewport_size({"width": 390, "height": 844})
        rows.nth(1).uncheck()
        rows.first.uncheck()
        field.fill("fixture")
        expect(page.locator('#tag_list_create_datalist option[value="fixture existing"]')).to_have_count(1)
        field.fill("fixture new tag")
        with page.expect_response(
            lambda response: "/api/v1/core/tags/create/" in response.url and response.request.method == "POST",
        ) as request:
            field.press("Enter")
        assert request.value.ok
        expect(page.get_by_role("link", name="fixture new tag", exact=True)).to_be_visible()
        assert page.url.startswith(url + "?q=")
        browser.close()
    assert Tag.objects.filter(name="fixture new tag").count() == 1


def test_tag_create_api_keeps_staff_permissions_and_csrf(django_user_model, admin_user):
    from django.conf import settings
    from django.contrib.auth.models import Permission
    from django.test import Client

    from archivebox.api.auth import get_or_create_api_token
    from archivebox.core.models import Tag

    url = reverse("api-1:tags_create")
    changelist = reverse("admin:core_tag_changelist")
    view_tag = Permission.objects.get(content_type__app_label="core", codename="view_tag")
    add_tag = Permission.objects.get(content_type__app_label="core", codename="add_tag")
    staff = django_user_model.objects.create_user(username="tag-creator", is_staff=True)
    staff.user_permissions.add(view_tag)
    session = Client(enforce_csrf_checks=True)
    session.force_login(staff)
    session.get(changelist, HTTP_HOST=ADMIN_TEST_HOST)
    csrf = session.cookies[settings.CSRF_COOKIE_NAME].value

    def create(name, **headers):
        return session.post(url, {"name": name}, content_type="application/json", HTTP_HOST=ADMIN_TEST_HOST, **headers)

    assert create("fixture denied", HTTP_X_CSRFTOKEN=csrf).status_code == 403
    staff.user_permissions.add(add_tag)
    assert create("fixture missing csrf").status_code == 403
    wrong = ("A" if csrf[0] != "A" else "B") + csrf[1:]
    assert create("fixture wrong csrf", HTTP_X_CSRFTOKEN=wrong).status_code == 403
    assert create("fixture scoped", HTTP_X_CSRFTOKEN=csrf).json()["created"]
    assert create("fixture scoped", HTTP_X_CSRFTOKEN=csrf).json()["created"] is False
    assert session.get(url, {"name": "fixture GET"}, HTTP_HOST=ADMIN_TEST_HOST).status_code == 405

    ordinary = django_user_model.objects.create_user(username="nonstaff-tag-creator")
    ordinary.user_permissions.add(add_tag)
    session.force_login(ordinary)
    assert create("fixture nonstaff", HTTP_X_CSRFTOKEN=csrf).status_code in {401, 403}
    session.logout()
    assert create("fixture anonymous", HTTP_X_CSRFTOKEN=csrf).status_code in {401, 403}

    assert create("fixture legacy token", HTTP_X_ARCHIVEBOX_API_KEY=require(get_or_create_api_token(admin_user)).token).json()["created"]
    assert set(Tag.objects.filter(name__startswith="fixture").values_list("name", flat=True)) == {"fixture legacy token", "fixture scoped"}


def test_tag_delete_requires_post_and_returns_to_list(admin_client, snapshot):
    from archivebox.core.models import Snapshot, Tag

    tag = Tag.objects.create(name="Delete one")
    snapshot.tags.add(tag)
    url = reverse("admin:core_tag_delete", args=[tag.pk])
    assert admin_client.get(url, HTTP_HOST=ADMIN_TEST_HOST).status_code == 405
    assert snapshot.tags.filter(pk=tag.pk).exists()

    response = admin_client.post(url, HTTP_HOST=ADMIN_TEST_HOST)
    assert response.status_code == 302
    assert response.url == reverse("admin:core_tag_changelist")
    assert not Tag.objects.filter(pk=tag.pk).exists()
    assert Snapshot.objects.filter(pk=snapshot.pk).exists()


def test_delete_selected_tags_returns_to_current_list(admin_client, snapshot):
    from archivebox.core.models import Snapshot, Tag

    first = Tag.objects.create(name="Delete first")
    second = Tag.objects.create(name="Delete second")
    keep = Tag.objects.create(name="Keep")
    snapshot.tags.add(first, second, keep)
    selected = {first.pk, second.pk}
    remaining_tags = set(Tag.objects.values_list("pk", flat=True)) - selected
    remaining_links = set(snapshot.tags.values_list("pk", flat=True)) - selected
    url = reverse("admin:core_tag_changelist") + "?q=Delete"
    response = admin_client.post(
        url,
        {"action": "delete_selected", "index": "0", "_selected_action": [first.pk, second.pk]},
        HTTP_HOST=ADMIN_TEST_HOST,
    )
    assert response.status_code == 302
    assert response.url == url
    assert set(Tag.objects.values_list("pk", flat=True)) == remaining_tags
    assert Snapshot.objects.filter(pk=snapshot.pk).exists()
    assert set(snapshot.tags.values_list("pk", flat=True)) == remaining_links


def test_tag_sidebar_delete_preserves_library_location_and_clears_deleted_filter(admin_client):
    from archivebox.core.models import Tag

    tag = Tag.objects.create(name="Delete from sidebar")
    library = reverse("admin:core_snapshot_changelist")
    response = admin_client.post(
        reverse("admin:core_tag_delete", args=[tag.pk]),
        {"return_to": f"{library}?sidebar=tags&tag={tag.pk}&tag_label=Delete+from+sidebar&q=keep&search_mode=meta"},
        HTTP_HOST=ADMIN_TEST_HOST,
    )
    assert response.status_code == 302
    assert response.url == f"{library}?sidebar=tags&q=keep&search_mode=meta"
    assert not Tag.objects.filter(pk=tag.pk).exists()


def test_tag_delete_checks_csrf_permissions_and_redirect_target(django_user_model):
    from django.conf import settings
    from django.contrib.auth.models import Permission
    from django.test import Client

    from archivebox.core.models import Tag

    tag = Tag.objects.create(name="Permission scoped")
    url = reverse("admin:core_tag_delete", args=[tag.pk])
    tags_url = reverse("admin:core_tag_changelist")
    staff = django_user_model.objects.create_user(username="tag-deleter", is_staff=True)
    staff.user_permissions.add(Permission.objects.get(content_type__app_label="core", codename="view_tag"))
    session = Client(enforce_csrf_checks=True)
    session.force_login(staff)
    assert session.get(tags_url, HTTP_HOST=ADMIN_TEST_HOST).status_code == 200
    csrf = session.cookies[settings.CSRF_COOKIE_NAME].value
    assert session.post(url, HTTP_HOST=ADMIN_TEST_HOST, HTTP_X_CSRFTOKEN=csrf).status_code == 403

    staff.user_permissions.add(Permission.objects.get(content_type__app_label="core", codename="delete_tag"))
    assert session.post(url, HTTP_HOST=ADMIN_TEST_HOST).status_code == 403
    assert Tag.objects.filter(pk=tag.pk).exists()
    # A model permission alone does not grant another creator's unused tag.
    hidden = session.post(url, HTTP_HOST=ADMIN_TEST_HOST, HTTP_X_CSRFTOKEN=csrf, HTTP_ACCEPT="application/json")
    assert hidden.status_code == 404
    assert Tag.objects.filter(pk=tag.pk).update(created_by=staff) == 1
    response = session.post(
        url,
        {"return_to": "//example.com/admin/core/snapshot/"},
        HTTP_HOST=ADMIN_TEST_HOST,
        HTTP_X_CSRFTOKEN=csrf,
    )
    assert response.status_code == 302
    assert response["Location"] == tags_url
    assert not Tag.objects.filter(pk=tag.pk).exists()


@pytest.mark.django_db(transaction=True)
def test_sidebar_list_and_detail_delete_tags_without_confirmation(live_server, admin_user, browser_runtime, snapshot):
    from playwright.sync_api import expect, sync_playwright

    from archivebox.core.models import Snapshot, Tag
    from archivebox.machine.models import Machine

    machine = Machine.current()
    assert machine.config is not None
    machine.config.update(BASE_URL=live_server.url, SERVER_SECURITY_MODE="safe-onedomain-nojsreplay")
    machine.save(update_fields=["config"])
    sidebar_tag = Tag.objects.create(name="Sidebar tag")
    other_tag = Tag.objects.create(name="Other sidebar tag")
    detail_tag = Tag.objects.create(name="Detail tag")
    list_tag = Tag.objects.create(name="List tag")
    snapshot.tags.add(sidebar_tag, other_tag, detail_tag, list_tag)
    library = live_server.url + reverse("admin:core_snapshot_changelist")
    tags_url = live_server.url + reverse("admin:core_tag_changelist")
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(executable_path=str(browser_runtime["chrome_binary"]), args=browser_runtime["chrome_args"])
        page = browser.new_page(viewport={"width": 1366, "height": 900})
        page.goto(live_server.url + "/admin/login/")
        page.get_by_label("Username:", exact=True).fill(admin_user.username)
        page.get_by_label("Password:", exact=True).fill("testpassword")
        page.get_by_role("button", name="Log in", exact=True).click()

        page.goto(f"{library}?sidebar=tags&tag={sidebar_tag.pk}")
        sidebar = page.locator(".folder-sidebar")
        navigation_start = page.evaluate("performance.timeOrigin")
        sidebar.get_by_role("link", name="Other sidebar tag", exact=True).hover()
        sidebar.get_by_role("button", name="Actions for Other sidebar tag", exact=True).click()
        page.get_by_role("menuitem", name="Delete tag", exact=True).click()
        expect(sidebar.get_by_role("link", name="Other sidebar tag", exact=True)).to_have_count(0)
        expect(page.locator(f'#result_list .tag-pill[data-tag-id="{other_tag.pk}"]')).to_have_count(0)
        expect(sidebar.get_by_role("link", name="Sidebar tag", exact=True)).to_have_attribute("aria-current", "page")
        assert page.url == f"{library}?sidebar=tags&tag={sidebar_tag.pk}"
        assert page.evaluate("performance.timeOrigin") == navigation_start
        sidebar.get_by_role("link", name="Sidebar tag", exact=True).hover()
        sidebar.get_by_role("button", name="Actions for Sidebar tag", exact=True).click()
        page.get_by_role("menuitem", name="Delete tag", exact=True).click()
        expect(page).to_have_url(f"{library}?sidebar=tags")
        expect(sidebar.get_by_role("link", name="Sidebar tag", exact=True)).to_have_count(0)

        page.goto(live_server.url + reverse("admin:core_tag_change", args=[detail_tag.pk]))
        page.locator("#id_name").fill("")
        page.locator(".admin-toolbar").get_by_role("button", name="Delete").click()
        expect(page).to_have_url(tags_url)
        expect(page.get_by_role("link", name="Detail tag", exact=True)).to_have_count(0)

        page.goto(tags_url + "?q=List")
        page.locator("#result_list tbody input.action-select").check()
        page.get_by_role("button", name="Delete Tags", exact=True).click()
        expect(page).to_have_url(tags_url + "?q=List")
        expect(page.get_by_role("link", name="List tag", exact=True)).to_have_count(0)
        browser.close()

    assert not Tag.objects.filter(pk__in=[sidebar_tag.pk, other_tag.pk, detail_tag.pk, list_tag.pk]).exists()
    assert Snapshot.objects.filter(pk=snapshot.pk).exists()


def test_tag_preview_uses_the_existing_count(admin_client, snapshot):
    from django.db import connection
    from django.test.utils import CaptureQueriesContext

    from archivebox.core.models import Tag

    tag = Tag.objects.create(name="Development")
    snapshot.tags.add(tag)
    with CaptureQueriesContext(connection) as queries:
        response = admin_client.get(reverse("admin:core_tag_change", args=[tag.pk]), HTTP_HOST=ADMIN_TEST_HOST)
    assert response.status_code == 200
    assert b"View all 1 tagged snapshots" in response.content
    counts = [q["sql"] for q in queries if "COUNT(" in q["sql"] and "core_snapshot_tags" in q["sql"]]
    assert len(counts) == 1 and "GROUP BY" in counts[0]
    assert not counts[0].startswith("SELECT COUNT(")
