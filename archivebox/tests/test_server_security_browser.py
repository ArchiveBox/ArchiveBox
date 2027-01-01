#!/usr/bin/env python3
# ci-runner: hosted
# ci-workers: 1
# A single all-plugin snapshot already runs multiple browsers and extractors.
# Keep the WACZ captures off the other full capture's CPU and disk budget.
"""Browser-level security mode tests using the existing Node/Puppeteer runtime."""

from __future__ import annotations

import json
import os
import time
import subprocess
import textwrap
from pathlib import Path
from urllib.parse import urlencode, urlsplit

import pytest
import requests
import yaml

from .conftest import run_python_cwd
from .conftest import (
    all_capture_plugins,
    capture_snapshot_page,
    cli_env,
    get_free_port,
    run_archivebox_cmd,
    start_archivebox_server as start_daemon_server,
    stop_archivebox_process,
    get_http_response,
    wait_for_log_pattern,
)


PUPPETEER_PROBE_SCRIPT = """\
const fs = require("node:fs");
const puppeteer = require("puppeteer");

async function login(page, config) {
  const result = {
    reachable: false,
    succeeded: false,
    finalUrl: null,
    status: null,
    error: null,
  };

  try {
    const response = await page.goto(config.adminLoginUrl, {
      waitUntil: "networkidle2",
      timeout: 15000,
    });
    result.reachable = true;
    result.status = response ? response.status() : null;

    const usernameInput = await page.$('input[name="username"]');
    const passwordInput = await page.$('input[name="password"]');
    if (!usernameInput || !passwordInput) {
      result.finalUrl = page.url();
      return result;
    }

    await usernameInput.type(config.username);
    await passwordInput.type(config.password);
    await Promise.all([
      page.waitForNavigation({waitUntil: "networkidle2", timeout: 15000}),
      page.click('button[type="submit"], input[type="submit"]'),
    ]);

    result.finalUrl = page.url();
    result.succeeded = !page.url().includes("/admin/login/");
    return result;
  } catch (error) {
    result.error = String(error);
    result.finalUrl = page.url();
    return result;
  }
}

async function main() {
  const config = JSON.parse(fs.readFileSync(0, "utf8"));
  const browser = await puppeteer.launch({
    executablePath: config.chromePath,
    headless: true,
    // Parallel workers each own their Chrome process. Use its private pipe
    // instead of waiting for a debugging port announcement on stderr.
    pipe: true,
    args: [
      "--no-sandbox",
      "--disable-dev-shm-usage",
      "--disable-background-networking",
    ],
  });

  const loginPage = await browser.newPage();
  const loginResult = await login(loginPage, config);
  await loginPage.close();

  const page = await browser.newPage();
  const consoleMessages = [];
  const requestFailures = [];
  page.on("console", (message) => {
    consoleMessages.push({type: message.type(), text: message.text()});
  });
  page.on("pageerror", (error) => {
    consoleMessages.push({type: "pageerror", text: String(error)});
  });
  page.on("requestfailed", (request) => {
    requestFailures.push({
      url: request.url(),
      error: request.failure() ? request.failure().errorText : "unknown",
    });
  });

  const response = await page.goto(config.dangerousUrl, {
    waitUntil: "networkidle2",
    timeout: 15000,
  });

  await page.waitForFunction(
    () => window.__dangerousScriptRan !== true || window.__probeResults !== undefined,
    {timeout: 15000},
  );

  const pageState = await page.evaluate(() => ({
    href: location.href,
    scriptRan: window.__dangerousScriptRan === true,
    probeResults: window.__probeResults || null,
    bodyText: document.body ? document.body.innerText.slice(0, 600) : "",
  }));

  const output = {
    mode: config.mode,
    login: loginResult,
    dangerousPage: {
      status: response ? response.status() : null,
      finalUrl: page.url(),
      contentSecurityPolicy: response ? response.headers()["content-security-policy"] || null : null,
      archiveboxSecurityMode: response ? response.headers()["x-archivebox-security-mode"] || null : null,
    },
    pageState,
    consoleMessages,
    requestFailures,
  };

  console.log(JSON.stringify(output));
  await browser.close();
}

main().catch((error) => {
  console.error(String(error));
  process.exit(1);
});
"""


PUPPETEER_FIRST_RUN_SETUP_SCRIPT = """\
const fs = require("node:fs");
const puppeteer = require("puppeteer");

async function main() {
  const config = JSON.parse(fs.readFileSync(0, "utf8"));
  const browser = await puppeteer.launch({
    executablePath: config.chromePath,
    headless: true,
    args: [
      "--no-sandbox",
      "--disable-dev-shm-usage",
      `--host-resolver-rules=MAP ${config.hostname} 127.0.0.1`,
    ],
  });
  const page = await browser.newPage();

  page.on("pageerror", error => console.error(error.message));
  page.on("response", response => {if (response.status() >= 400) console.error(response.url(), response.status())});
  await page.goto(config.loginUrl, {waitUntil: "networkidle2", timeout: 15000});
  const firstAdminForm = await page.$("#first-admin-form");
  if (!firstAdminForm) throw new Error("First admin setup form was not shown");
  const firstAdminText = await page.$eval("body", (element) => element.innerText);
  if (firstAdminText.includes("archivebox manage createsuperuser")) {
    throw new Error("First admin setup showed the alternate CLI account flow");
  }
  if (firstAdminText.includes("Ask an ArchiveBox superuser")) {
    throw new Error("First admin setup incorrectly asked for an existing superuser");
  }
  await page.type('input[name="username"]', config.username);
  await page.type('input[name="password1"]', config.password);
  await page.type('input[name="password2"]', config.password);
  await Promise.all([
    page.waitForNavigation({waitUntil: "networkidle2", timeout: 15000}),
    page.click('button[type="submit"], input[type="submit"]'),
  ]);
  await page.waitForSelector("#archivebox-setup-wizard", {timeout: 15000});

  const sections = await page.$$eval("#archivebox-setup-wizard details[data-section]", rows =>
    rows.map(row => [row.dataset.section, row.open]));
  if (JSON.stringify(sections) !== JSON.stringify(["ingress","auth","permissions","storage","providers","persona"].map(name => [name,false]))) {
    throw new Error("Expected six collapsed setup sections: " + JSON.stringify(sections));
  }
  if (await page.$("#archivebox-setup-wizard [data-config-key=PUBLIC_INDEX], #archivebox-setup-public-index")) {
    throw new Error("Setup exposed the public index setting");
  }
  await page.waitForSelector('[data-section="providers"][data-status="optional"] .abx-setup-status[aria-label="Optional"]');
  await page.waitForSelector('[data-section="permissions"] select[data-config-key="PERMISSIONS"]');
  const modes = await page.$$eval('[data-section="ingress"] select option', list => list.map(option => option.value));
  if (JSON.stringify(modes) !== JSON.stringify(["auto", "safe-subdomains-fullreplay", "safe-onedomain-nojsreplay", "unsafe-onedomain-noadmin", "danger-onedomain-fullreplay"])) {
    throw new Error("Missing Machine security modes: " + JSON.stringify(modes));
  }
  await page.click('[data-section="auth"] > summary');
  const guides = await page.$$eval('[data-auth] .allauth-guides a', links => links.map(link => link.href));
  for (const slug of ["google", "github", "microsoft", "okta", "oauth2", "auth0", "gitlab", "index"]) {
    if (!guides.includes("https://docs.allauth.org/en/latest/socialaccount/providers/" + slug + ".html")) {
      throw new Error("Missing django-allauth guide for " + slug);
    }
  }
  await page.waitForSelector('[data-auth] input[data-config-key="LDAP_ENABLED"]');
  await page.waitForSelector('[data-auth] input[data-config-key="ALLAUTH_ENABLED"]');
  await page.select('[data-auth] select[data-config-key="REGISTRATION_MODE"]', 'open');
  await page.click('[data-section="auth"] > summary');
  for (const [section, selector] of [
    ["storage", ".storage .providers input[value=local]:checked"],
    ["providers", "#providers[open] [data-config-key=OPENCODE_ENABLED]"],
    ["persona", "#plugin-panel-system-crawl_defaults [data-config-key=CRAWL_MAX_URLS]"],
  ]) {
    await page.click('[data-section="' + section + '"] > summary');
    const frame = await (await page.$('[data-section="' + section + '"] iframe')).contentFrame();
    await frame.waitForSelector(selector);
    if (await frame.$("#archivebox-setup-wizard")) throw Error("Nested setup wizard in " + section);
    if (section === "storage") {
      const ready = '[data-section="storage"][data-status="ready"]:not([data-unsaved])';
      for (const provider of ["local", "s3"]) {
        await frame.click('.providers input[value=' + provider + ']');
        await Promise.all([frame.waitForNavigation(), frame.click('.storage-actions button')]);
        if (!await page.$(ready)) throw Error("Browsing " + provider + " should preserve the local storage default");
        if (provider === "local") {
          await Promise.all([frame.waitForNavigation(), frame.click('.destination a')]);
        }
      }
      const bucket = await frame.waitForSelector('[name=bucket_name]', {visible: true});
      await bucket.type('archivebox-captures');
      if (!await page.$('[data-section="storage"][data-status="warning"][data-unsaved]')) throw Error("Missing unsaved storage warning");
      await bucket.evaluate(input => input.select());
      await page.keyboard.press("Backspace");
      if (await bucket.evaluate(input => input.value)) throw Error("Bucket was not cleared");
      if (!await page.$(ready)) throw Error("Clearing the bucket should restore the local storage default");
    }
    if (section === "persona") {
      await frame.waitForSelector('[data-plugin=crawl_defaults][aria-selected=true]');
      const count = await frame.waitForSelector('#plugin-panel-system-crawl_defaults input[type=number]', {visible: true});
      await count.focus();
      await count.evaluate(input => input.select());
      await count.type("371");
      await page.keyboard.press("Tab");
    }
    await page.click('[data-section="' + section + '"] > summary');
  }
  await page.click('[data-section="permissions"] > summary');
  if (await page.$eval('[data-section="permissions"] select', input => input.value !== 'private') ||
      await page.$eval('[data-section="permissions"] input[type=checkbox]', input => input.checked)) {
    throw new Error("Fresh setup should default to private snapshots and admin-only submissions");
  }
  for (const visibility of ["public", "unlisted", "private"]) {
    const [selected] = await page.select('[data-section="permissions"] select[data-config-key="PERMISSIONS"]', visibility);
    if (selected !== visibility || !await page.$('[data-section="permissions"][data-status="ready"] .abx-setup-status[aria-label="Ready"]')) {
      throw new Error("Valid snapshot visibility should be ready: " + visibility);
    }
  }
  const originalViewport = page.viewport();
  await page.setViewport({width: 390, height: 844});
  const mobileLayout = await page.$eval("#archivebox-setup-archivedotorg", (input) => {
    const label = input.closest("label");
    const panel = input.closest(".abx-setup-panel");
    label.scrollIntoView({block: "start", inline: "nearest"});
    const bounds = panel.getBoundingClientRect();
    const control = label.getBoundingClientRect();
    return {
      dialogFits: bounds.top >= 0 && bounds.bottom <= innerHeight,
      disclosureFits: control.top >= bounds.top && control.bottom <= bounds.bottom,
      dialog: {top: bounds.top, bottom: bounds.bottom},
      disclosure: {top: control.top, bottom: control.bottom},
      viewportHeight: innerHeight,
    };
  });
  if (!mobileLayout.dialogFits || !mobileLayout.disclosureFits) {
    throw new Error(`The Wayback setup option is clipped on mobile: ${JSON.stringify(mobileLayout)}`);
  }
  await page.setViewport(originalViewport);

  const waybackControl = await page.waitForSelector("#archivebox-setup-archivedotorg", {visible: true});
  if (!await waybackControl.evaluate((input) => input.checked)) {
    throw new Error("Fresh setup did not preserve the default Wayback submission setting");
  }
  await waybackControl.click();
  if (await waybackControl.evaluate((input) => input.checked)) {
    throw new Error("Could not turn off Wayback submission in the setup wizard");
  }

  await page.click('[data-section="ingress"] > summary');
  const base = await page.waitForSelector('[data-section="ingress"] input[data-config-key="BASE_URL"]', {visible:true});
  const origin = await base.evaluate(input => input.value);
  await base.evaluate(input => input.select());
  await base.type(origin + '/archive');
  if (!await page.$('#archivebox-setup-review:disabled') || !await page.$('[data-section="ingress"][data-status="warning"]')) {
    throw Error("A BASE_URL containing a path should block setup");
  }
  await base.evaluate(input => input.select());
  await base.type(origin);
  await page.$eval(
    'input[name="archivebox-hosting-location"][value="private"]',
    (input) => input.click(),
  );
  const privateHostingSelected = await page.$eval(
    'input[name="archivebox-hosting-location"][value="private"]',
    (input) => input.checked,
  );
  if (!privateHostingSelected) throw new Error("Private Server option was not selected");
  await page.$eval('input[name="archivebox-dns-mode"][value="single"]', (input) => input.click());
  await page.$eval('input[name="archivebox-tls-mode"][value="none"]', (input) => input.click());
  await page.select('[data-section="ingress"] select', "safe-onedomain-nojsreplay");
  await page.waitForFunction(
    () => !document.querySelector("#archivebox-setup-review").disabled,
    {timeout: 30000},
  );
  await Promise.all([
    page.waitForNavigation({waitUntil: "networkidle2", timeout: 15000}),
    page.$eval("#archivebox-setup-review", (button) => button.click()),
  ]);

  if (await page.$("#machine_form, #archivebox-setup-wizard")) {
    throw new Error("Finish setup should save directly and return to the admin");
  }
  await page.reload({waitUntil: "networkidle2", timeout: 15000});
  if (await page.$("#archivebox-setup-wizard")) {
    throw new Error("Setup wizard remained visible after BASE_URL was saved");
  }

  console.log(JSON.stringify({finalUrl: page.url(), bodyText: await page.$eval("body", el => el.innerText.slice(0, 500))}));
  await browser.close();
}

main().catch((error) => {
  console.error(error.stack);
  process.exit(1);
});
"""


PUPPETEER_WACZ_PREVIEW_SCRIPT = """\
const fs = require("node:fs");
const puppeteer = require("puppeteer");
let probePage;
let probeBrowser;
let probeStage = "launch";
const probeConsoleMessages = [];
const probeRequestFailures = [];
const probeDownloads = [];
// Failure-only, bounded metadata: never retain response headers, URLs or bodies.
const probeSnapshotResponses = [];
let probeSnapshotResponsesDropped = 0;
functiwhen serving the fileResponseMetadata(url, status, location, fromServiceWorker) {
  const source = new URL(url);
  if (!source.pathname.startsWith("/_static/w/")) return null;
  let redirect = "none";
  if (location) {
    try {
      const target = new URL(location, source);
      if (target.href === source.href) redirect = "same-url";
      else if (target.origin !== source.origin) redirect = "different-origin";
      else if (target.pathname === source.pathname) redirect = "same-path";
      else if (target.pathname.startsWith("/_static/w/")) redirect = "other-snapshot-path";
      else redirect = "other-local-path";
    } catch (_error) {
      redirect = "invalid-location";
    }
  }
  return {status, redirect, fromServiceWorker};
}


function isDescendantOf(frame, ancestor) {
  let parent = frame.parentFrame();
  while (parent) {
    if (parent === ancestor) return true;
    parent = parent.parentFrame();
  }
  return false;
}

async function frameText(frame) {
  try {
    return await frame.evaluate(() => {
      const body = document.body ? document.body.innerText : "";
      const root = document.documentElement ? document.documentElement.innerText : "";
      return body || root || "";
    });
  } catch (_error) {
    return "";
  }
}

async function readPreviewText(page, expectedText) {
  const frames = page.frames();
  const previewFrame = frames.find((frame) => {
    const url = frame.url();
    return url.includes("/archivewebpage/archivewebpage.wacz") && url.includes("preview=1");
  });

  const frameState = [];
  for (const frame of frames) {
    if (!previewFrame || !isDescendantOf(frame, previewFrame) || !frame.url().includes("/_static/w/")) continue;
    const text = await frameText(frame);
    frameState.push({
      name: frame.name(),
      url: frame.url(),
      isPreview: frame === previewFrame,
      underPreview: previewFrame ? isDescendantOf(frame, previewFrame) : false,
      textSample: text.slice(0, 240),
    });
    if (text.includes(expectedText)) {
      return {
        matched: true,
        previewUrl: previewFrame.url(),
        matchedFrameUrl: frame.url(),
        matchedFrameName: frame.name(),
        bodyChildren: await frame.evaluate(() => document.body.childElementCount),
        textSample: text.slice(0, 400),
      };
    }
  }
  return {matched: false, frames: frameState};
}


async function main() {
  const config = JSON.parse(fs.readFileSync(0, "utf8"));
  const browser = await puppeteer.launch({
    executablePath: config.chromePath,
    headless: true,
    args: [
      "--no-sandbox",
      "--disable-dev-shm-usage",
      "--disable-background-networking",
    ],
  });
  probeBrowser = browser;
  const downloadSession = await browser.target().createCDPSession();
  await downloadSession.send('Browser.setDownloadBehavior', {behavior: 'default', eventsEnabled: true});
  downloadSession.on('Browser.downloadWillBegin', ({url, suggestedFilename}) => probeDownloads.push({url, suggestedFilename}));

  const page = await browser.newPage();
  probePage = page;
  const startupCardUrls = [];
  let mainFrameLoaded = false;
  page.on("request", (request) => {
    if (!mainFrameLoaded && request.isNavigationRequest()
        && request.frame()?.parentFrame() === page.mainFrame()
        && new URL(request.url()).pathname.startsWith("/_card/")) {
      startupCardUrls.push(request.url());
    }
  });
  page.on("response", (response) => {
    if (response.request().resourceType() !== "document") return;
    const metadata = snapshotResponseMetadata(
      response.url(), response.status(), response.headers().location,
      response.fromServiceWorker(),
    );
    if (!metadata) return;
    if (probeSnapshotResponses.length < 64) probeSnapshotResponses.push(metadata);
    else probeSnapshotResponsesDropped += 1;
  });
  page.on("console", (message) => {
    if (message.text() === "archivebox-probe-main-frame-loaded") mainFrameLoaded = true;
    probeConsoleMessages.push({type: message.type(), text: message.text()});
  });
  page.on("pageerror", (error) => {
    probeConsoleMessages.push({type: "pageerror", text: String(error)});
  });
  page.on("requestfailed", (request) => {
    probeRequestFailures.push({
      url: request.url(),
      error: request.failure() ? request.failure().errorText : "unknown",
    });
  });

  await page.evaluateOnNewDocument(() => {
    window.previewPreloadObserved = false;
    window.previewPaintedObserved = false;
    document.addEventListener("load", (event) => {
      if (window === window.top && event.target.id === "main-frame"
          && event.target.src.includes("/archivewebpage/archivewebpage.wacz")) {
        console.debug("archivebox-probe-main-frame-loaded");
      }
    }, true);
    window.addEventListener('message', (event) => {
      if (event.source === document.getElementById('main-frame')?.contentWindow && event.data?.type === 'archivebox-replay-painted') {
        window.previewPaintedObserved = true;
      }
    });
    new MutationObserver((records) => {
      if (records.some((record) => Array.from(record.addedNodes).some((node) => node.id === 'preview-preload'))) {
        window.previewPreloadObserved = true;
      }
    }).observe(document, {childList: true, subtree: true});
  });
  probeStage = "detail navigation";
  const response = await page.goto(config.detailUrl, {
    waitUntil: "domcontentloaded",
    timeout: 30000,
  });
  probeStage = "preview frame navigation";
  await page.waitForFrame((frame) => {
    const url = frame.url();
    return url.includes("/archivewebpage/archivewebpage.wacz") && url.includes("preview=1");
  });
  probeStage = "explicit snapshot painted";
  await page.waitForFunction(() =>
    window.previewPaintedObserved,
    {polling: 50, timeout: 10000});
  const selectionState = await page.evaluate(() => ({
    preloadObserved: window.previewPreloadObserved,
    coverPresent: !!document.getElementById('preview-screenshot-cover'),
    selectedPlugin: document.querySelector('.selected-card[data-plugin-name]')?.dataset.pluginName,
    screenshot: !!document.querySelector('.thumb-card[data-plugin-name="screenshot"] iframe'),
  }));
  probeStage = "captured page content";
  const previewResult = await readPreviewText(page, config.expectedText);

  console.log(JSON.stringify({
    detailUrl: config.detailUrl,
    status: response ? response.status() : null,
    finalUrl: page.url(),
    previewResult,
    startupCardUrls,
    selectionState,
    downloads: probeDownloads,
    consoleMessages: probeConsoleMessages,
    requestFailures: probeRequestFailures,
  }));
  await browser.close();
}

main().catch(async (error) => {
  const page = probePage;
  const diagnostics = {
    stage: probeStage,
    snapshotResponses: probeSnapshotResponses,
    snapshotResponsesDropped: probeSnapshotResponsesDropped,
    error: String(error),
    stack: error.stack,
    finalUrl: page ? page.url() : null,
    frames: page ? page.frames().map((frame) => ({name: frame.name(), url: frame.url()})) : [],
    consoleMessages: probeConsoleMessages,
    requestFailures: probeRequestFailures,
  };
  if (page && !page.isClosed()) {
    try {
      diagnostics.document = await Promise.race([
        page.evaluate(() => ({
          title: document.title,
          preloadObserved: window.previewPreloadObserved,
          snapshotObserved: window.previewPaintedObserved,
          coverPresent: !!document.getElementById('preview-screenshot-cover'),
          bodyText: document.body?.innerText.slice(0, 1000),
          frameSources: Array.from(document.querySelectorAll("iframe")).map((frame) => frame.src),
        })),
        new Promise((resolve) => setTimeout(() => resolve("document inspection timed out"), 2000)),
      ]);
    } catch (inspectionError) {
      diagnostics.document = String(inspectionError);
    }
  }
  console.error(JSON.stringify(diagnostics));
  if (probeBrowser) await probeBrowser.close();
  process.exit(1);
});
"""


def _seed_archive(data_dir: Path) -> dict[str, object]:
    script = textwrap.dedent(
        """
        import json
        import os
        from pathlib import Path
        from django.utils import timezone

        os.environ.setdefault("DJANGO_SETTINGS_MODULE", "archivebox.core.settings")
        import django
        django.setup()

        from django.contrib.auth import get_user_model
        from archivebox.core.models import Snapshot
        from archivebox.crawls.models import Crawl

        User = get_user_model()
        admin, _ = User.objects.get_or_create(
            username="testadmin",
            defaults={"email": "admin@example.com", "is_staff": True, "is_superuser": True},
        )
        admin.set_password("testpassword")
        admin.save()

        snapshots = {}
        fixture_specs = (
            ("attacker", "https://archivebox.io/entry", "Attacker Snapshot", "ATTACKER_SECRET"),
            ("victim", "https://news.ycombinator.com/private", "Victim Snapshot", "VICTIM_SECRET"),
        )

        for slug, url, title, secret in fixture_specs:
            crawl = Crawl.objects.create(
                urls=url,
                created_by=admin,
                status=Crawl.StatusChoices.SEALED,
                retry_at=timezone.now(),
            )
            snapshot = Snapshot.objects.create(
                url=url,
                title=title,
                crawl=crawl,
                status=Snapshot.StatusChoices.SEALED,
                downloaded_at=timezone.now(),
            )
            output_dir = Path(snapshot.output_dir)
            output_dir.mkdir(parents=True, exist_ok=True)
            (output_dir / "safe.json").write_text(
                json.dumps({"slug": slug, "secret": secret}),
                encoding="utf-8",
            )
            if slug == "attacker":
                (output_dir / "dangerous.html").write_text(
                    '''
                    <!doctype html>
                    <html>
                      <body>
                        <h1>Dangerous Snapshot Fixture</h1>
                        <script>
                          window.__dangerousScriptRan = true;
                          (async () => {
                            const params = new URLSearchParams(location.search);
                            const targets = {
                              own: params.get("own") || "safe.json",
                              victim: params.get("victim"),
                              admin: params.get("admin"),
                              api: params.get("api"),
                            };
                            const results = {};
                            for (const [label, url] of Object.entries(targets)) {
                              if (!url) continue;
                              try {
                                const response = await fetch(url, {credentials: "include"});
                                const text = await response.text();
                                results[label] = {
                                  ok: true,
                                  status: response.status,
                                  url: response.url,
                                  sample: text.slice(0, 120),
                                  title: new DOMParser().parseFromString(text, "text/html").title,
                                };
                              } catch (error) {
                                results[label] = {
                                  ok: false,
                                  error: String(error),
                                };
                              }
                            }
                            window.__probeResults = results;
                            const pre = document.createElement("pre");
                            pre.id = "probe-results";
                            pre.textContent = JSON.stringify(results);
                            document.body.appendChild(pre);
                          })().catch((error) => {
                            window.__probeResults = {fatal: String(error)};
                          });
                        </script>
                      </body>
                    </html>
                    ''',
                    encoding="utf-8",
                )
            snapshots[slug] = {
                "id": str(snapshot.id),
                "domain": snapshot.domain,
            }

        print(json.dumps({
            "username": "testadmin",
            "password": "testpassword",
            "snapshots": snapshots,
        }))
        """,
    )
    stdout, stderr, returncode = run_python_cwd(script, cwd=data_dir, timeout=120)
    assert returncode == 0, stderr
    return json.loads(stdout.strip())


def _build_probe_config(
    mode: str,
    port: int,
    fixture: dict[str, object],
    runtime: dict[str, Path | str],
) -> dict[str, str]:
    snapshots = fixture["snapshots"]
    assert isinstance(snapshots, dict)
    assert isinstance(fixture["username"], str) and isinstance(fixture["password"], str)
    attacker = snapshots["attacker"]
    victim = snapshots["victim"]
    base_origin = f"http://archivebox.localhost:{port}"
    attacker_id = attacker["id"]
    victim_id = victim["id"]

    if mode == "safe-subdomains-fullreplay":
        attacker_origin = f"http://{attacker_id}.archivebox.localhost:{port}"
        victim_url = f"http://{victim_id}.archivebox.localhost:{port}/safe.json"
        dangerous_base = f"{attacker_origin}/dangerous.html"
        admin_origin = f"http://admin.archivebox.localhost:{port}"
    else:
        attacker_origin = base_origin
        victim_url = f"{base_origin}/snapshot/{victim_id}/safe.json"
        dangerous_base = f"{base_origin}/snapshot/{attacker_id}/dangerous.html"
        admin_origin = base_origin

    query = urlencode(
        {
            "own": "safe.json",
            "victim": victim_url,
            "admin": f"{admin_origin}/admin/",
            "api": f"{admin_origin}/api/v1/docs",
        },
    )

    return {
        "mode": mode,
        "chromePath": str(runtime["chrome_binary"]),
        "adminLoginUrl": f"{admin_origin}/admin/login/",
        "dangerousUrl": f"{dangerous_base}?{query}",
        "username": fixture["username"],
        "password": fixture["password"],
    }


def _run_browser_probe(
    data_dir: Path,
    runtime: dict[str, Path | str],
    mode: str,
    fixture: dict[str, object],
    tmp_path: Path,
) -> dict[str, object]:
    port = get_free_port()
    server_env = os.environ.copy()
    server_env.pop("DATA_DIR", None)
    server_env.update(
        {
            "BIND_ADDR": f"127.0.0.1:{port}",
            "BASE_URL": f"http://archivebox.localhost:{port}",
            "ALLOWED_HOSTS": "*",
            "SERVER_SECURITY_MODE": mode,
            "USE_COLOR": "False",
            "SHOW_PROGRESS": "False",
            "SAVE_ARCHIVEDOTORG": "False",
            "SAVE_TITLE": "False",
            "SAVE_FAVICON": "False",
            "SAVE_WGET": "False",
            "SAVE_WARC": "False",
            "SAVE_PDF": "False",
            "SAVE_SCREENSHOT": "False",
            "SAVE_DOM": "False",
            "SAVE_SINGLEFILE": "False",
            "SAVE_READABILITY": "False",
            "SAVE_MERCURY": "False",
            "SAVE_GIT": "False",
            "SAVE_YTDLP": "False",
            "SAVE_HEADERS": "False",
            "SAVE_HTMLTOTEXT": "False",
            "USE_CHROME": "False",
        },
    )
    server_log_path = tmp_path / f"{mode}_server.log"
    with server_log_path.open("w", encoding="utf-8") as server_log_file:
        process = run_archivebox_cmd(
            ["server", "--debug", "--nothreading", f"127.0.0.1:{port}"],
            cwd=data_dir,
            env=server_env,
            stdout=server_log_file,
            stderr=subprocess.STDOUT,
            start_new_session=True,
            wait=False,
        )
    supervisord_log_path = data_dir / "logs" / "supervisord.log"
    runserver_log_path = data_dir / "logs" / "worker_runserver.log"
    try:
        wait_for_log_pattern(
            supervisord_log_path,
            r"success: worker_runserver entered RUNNING state,",
            timeout=30,
        )
        deadline = time.monotonic() + 30
        last_exc: Exception | None = None
        while time.monotonic() < deadline:
            try:
                get_http_response(
                    port,
                    f"archivebox.localhost:{port}",
                    timeout=2,
                    process=process,
                )
                break
            except (AssertionError, requests.RequestException) as exc:
                last_exc = exc
                time.sleep(0.2)
        else:
            raise AssertionError(f"server did not become HTTP-ready: {last_exc}")
    except AssertionError as exc:
        stop_archivebox_process(process)
        server_log = server_log_path.read_text(encoding="utf-8", errors="replace")
        supervisord_log = supervisord_log_path.read_text(encoding="utf-8", errors="replace") if supervisord_log_path.exists() else ""
        runserver_log = runserver_log_path.read_text(encoding="utf-8", errors="replace") if runserver_log_path.exists() else ""
        raise AssertionError(
            f"{exc}\n\nSERVER LOG:\n{server_log}\n\nSUPERVISORD LOG:\n{supervisord_log}\n\nRUNSERVER LOG:\n{runserver_log}",
        ) from exc

    probe_path = tmp_path / "server_security_probe.js"
    probe_path.write_text(PUPPETEER_PROBE_SCRIPT, encoding="utf-8")
    probe_config = _build_probe_config(mode, port, fixture, runtime)

    env = os.environ.copy()
    env["NODE_PATH"] = str(runtime["node_path"])
    env["NODE_MODULES_DIR"] = str(runtime["node_modules_dir"])
    env["CHROME_BINARY"] = str(runtime["chrome_binary"])
    env["USE_COLOR"] = "False"

    try:
        result = subprocess.run(
            [str(runtime["node_binary"]), str(probe_path)],
            cwd=data_dir,
            env=env,
            input=json.dumps(probe_config),
            capture_output=True,
            text=True,
            timeout=120,
        )
    finally:
        stop_archivebox_process(process)
        server_log = server_log_path.read_text(encoding="utf-8", errors="replace")

    assert result.returncode == 0, f"{result.stderr}\n\nSERVER LOG:\n{server_log}"
    return json.loads(result.stdout.strip())


def _get_archivewebpage_capture(data_dir: Path, url: str) -> dict[str, str]:
    from archivebox.core.models import ArchiveResult, Snapshot
    from archivebox.tests.test_orm_helpers import public_snapshot, use_archivebox_db

    with use_archivebox_db(data_dir):
        snapshot = Snapshot.objects.get(url=url)
        if urlsplit(url).hostname in {"localhost", "127.0.0.1"}:
            snapshot = public_snapshot(snapshot)
        result = ArchiveResult.objects.get(
            snapshot=snapshot,
            plugin="archivewebpage",
            hook_name="on_Snapshot__65_archivewebpage_stop",
        )
        wacz_path = Path(snapshot.output_dir) / "archivewebpage" / "archivewebpage.wacz"
        assert result.status == ArchiveResult.StatusChoices.SUCCEEDED
        assert wacz_path.is_file()
        return {
            "snapshot_id": str(snapshot.id),
            "snapshot_path": snapshot.url_path,
            "result_id": str(result.id),
            "wacz_path": str(wacz_path),
        }


@pytest.mark.timeout(180)
def test_unconfigured_public_host_superuser_can_reach_setup_wizard(tmp_path: Path, browser_runtime) -> None:
    port = get_free_port()
    public_hostname = "archivebox.example.test"
    public_host = f"{public_hostname}:{port}"
    env = cli_env(
        port=port,
        disable_extractors=True,
        ALLOWED_HOSTS="*",
        BIND_ADDR=f"127.0.0.1:{port}",
        SEARCH_BACKEND_SONIC_HOST_NAME="127.0.0.1",
        SEARCH_BACKEND_SONIC_PORT=str(get_free_port()),
    )
    env.pop("BASE_URL", None)
    env.pop("SERVER_SECURITY_MODE", None)
    # This test checks the fresh Wayback default, not the no-extractors selector.
    env.pop("PLUGINS", None)
    env.pop("SAVE_ARCHIVEDOTORG", None)
    init_result = run_archivebox_cmd(["init", "--quick"], cwd=tmp_path, env=env, timeout=60)
    assert init_result.returncode == 0, init_result.stderr or init_result.stdout

    process = start_daemon_server(
        tmp_path,
        port=port,
        env=env,
        daemonize=False,
        log_name="first_run_public_host.log",
    )
    probe_path = tmp_path / "first_run_setup.js"
    probe_path.write_text(PUPPETEER_FIRST_RUN_SETUP_SCRIPT, encoding="utf-8")
    browser_env = os.environ.copy()
    browser_env["NODE_PATH"] = str(browser_runtime["node_path"])

    try:
        for blocked_path in (
            "/api/v1/auth/get_api_token",
            "/admin/machine/machine/00000000-0000-0000-0000-000000000000/change/",
        ):
            blocked_response = requests.post(
                f"http://127.0.0.1:{port}{blocked_path}",
                headers={"Host": public_host},
                timeout=15,
            )
            assert blocked_response.status_code == 403
            assert "control plane disabled" in blocked_response.text.lower()

        result = subprocess.run(
            [str(browser_runtime["node_binary"]), str(probe_path)],
            cwd=tmp_path,
            env=browser_env,
            input=json.dumps(
                {
                    "chromePath": str(browser_runtime["chrome_binary"]),
                    "hostname": public_hostname,
                    "loginUrl": f"http://{public_host}/admin/login/?next=/admin/",
                    "username": "testadmin",
                    "password": "ArchiveBox-test-9vK!",
                },
            ),
            capture_output=True,
            text=True,
            timeout=90,
        )
        assert result.returncode == 0, result.stderr or result.stdout
    finally:
        stop_archivebox_process(process)

    for key, expected in (
        ("BASE_URL", f"http://{public_host}"),
        ("SERVER_SECURITY_MODE", "safe-onedomain-nojsreplay"),
        ("ARCHIVEDOTORG_ENABLED", "false"),
        ("PERMISSIONS", "private"),
        ("PUBLIC_ADD_VIEW", "false"),
        ("REGISTRATION_MODE", "open"),
    ):
        config_result = run_archivebox_cmd(["config", "--get", key], cwd=tmp_path, env=env, timeout=60)
        assert config_result.returncode == 0, config_result.stderr or config_result.stdout
        assert expected in config_result.stdout

    import sqlite3

    with sqlite3.connect(tmp_path / "index.sqlite3") as db:
        row = db.execute("SELECT config FROM personas_persona WHERE name = 'Default'").fetchone()
        assert row
        persona = json.loads(row[0])
        assert persona["PERMISSIONS"] == "private"
        assert persona["CRAWL_MAX_URLS"] == 371

    compose_text = (Path(__file__).resolve().parents[2] / "docker-compose.yml").read_text()
    compose = yaml.safe_load(compose_text)
    archivebox_environment = compose["services"]["archivebox"]["environment"]
    assert "Open /admin/ on the hostname or IP used to reach ArchiveBox" in compose_text
    assert "manage createsuperuser" not in compose_text
    assert compose["services"]["archivebox"]["restart"] == "unless-stopped"
    assert "BASE_URL" in archivebox_environment
    assert "SERVER_SECURITY_MODE" in archivebox_environment
    assert all("ARCHIVEBOX_INGRESS_BASE_URL" not in value for value in archivebox_environment)
    assert compose["services"]["archivebox"]["ports"] == ["${ARCHIVEBOX_PORT:-5797}:5797"]
    assert set(compose["services"]) == {"archivebox"}


def _run_wacz_preview_probe(
    data_dir: Path,
    runtime: dict[str, Path | str],
    detail_url: str,
    tmp_path: Path,
    expected_text: str,
) -> dict[str, object]:
    probe_path = tmp_path / "wacz_preview_probe.js"
    probe_path.write_text(PUPPETEER_WACZ_PREVIEW_SCRIPT, encoding="utf-8")

    env = os.environ.copy()
    env["NODE_PATH"] = str(runtime["node_path"])
    env["NODE_MODULES_DIR"] = str(runtime["node_modules_dir"])
    env["CHROME_BINARY"] = str(runtime["chrome_binary"])
    env["USE_COLOR"] = "False"

    result = subprocess.run(
        [str(runtime["node_binary"]), str(probe_path)],
        cwd=data_dir,
        env=env,
        input=json.dumps(
            {
                "chromePath": str(runtime["chrome_binary"]),
                "detailUrl": detail_url,
                "expectedText": expected_text,
            },
        ),
        capture_output=True,
        text=True,
        timeout=120,
    )
    server_log_path = data_dir / "archivewebpage_server.log"
    server_log = server_log_path.read_text(encoding="utf-8", errors="replace")[-16000:] if server_log_path.exists() else ""
    assert result.returncode == 0, f"{result.stderr or result.stdout}\n\nSERVER LOG:\n{server_log}"
    return json.loads(result.stdout.strip())


@pytest.mark.parametrize(
    ("mode", "expected"),
    [
        (
            "safe-subdomains-fullreplay",
            {
                "login_succeeds": True,
                "script_ran": True,
                "victim_ok": False,
                "admin_ok": False,
                "admin_status": None,
                "api_ok": False,
                "api_status": None,
                "csp_contains": None,
            },
        ),
        (
            "safe-onedomain-nojsreplay",
            {
                "login_succeeds": True,
                "script_ran": False,
                "victim_ok": None,
                "admin_ok": None,
                "admin_status": None,
                "api_ok": None,
                "api_status": None,
                "csp_contains": "sandbox",
            },
        ),
        (
            "unsafe-onedomain-noadmin",
            {
                "login_succeeds": False,
                "login_status": 403,
                "script_ran": True,
                "victim_ok": True,
                "victim_status": 200,
                "admin_ok": True,
                "admin_status": 403,
                "api_ok": True,
                "api_status": 403,
                "csp_contains": None,
            },
        ),
        (
            "danger-onedomain-fullreplay",
            {
                "login_succeeds": True,
                "script_ran": True,
                "victim_ok": True,
                "victim_status": 200,
                "admin_ok": True,
                "admin_status": 200,
                "api_ok": True,
                "api_status": 200,
                "csp_contains": None,
            },
        ),
    ],
)
def test_server_security_modes_in_chrome(
    initialized_archive: Path,
    browser_runtime,
    tmp_path: Path,
    mode: str,
    expected: dict[str, object],
) -> None:
    fixture = _seed_archive(initialized_archive)
    result = _run_browser_probe(initialized_archive, browser_runtime, mode, fixture, tmp_path)

    login = result["login"]
    dangerous_page = result["dangerousPage"]
    page_state = result["pageState"]
    assert isinstance(login, dict) and isinstance(dangerous_page, dict) and isinstance(page_state, dict)
    assert isinstance(result["consoleMessages"], list)
    probe_results = page_state["probeResults"] or {}
    console_texts = [entry["text"] for entry in result["consoleMessages"]]

    assert dangerous_page["status"] == 200
    assert dangerous_page["archiveboxSecurityMode"] == mode
    assert page_state["scriptRan"] is expected["script_ran"]
    assert login["succeeded"] is expected["login_succeeds"]

    login_status = expected.get("login_status")
    if login_status is not None:
        assert login["status"] == login_status

    csp_contains = expected.get("csp_contains")
    if csp_contains:
        assert isinstance(csp_contains, str)
        csp = dangerous_page["contentSecurityPolicy"] or ""
        assert csp_contains in csp
    else:
        assert dangerous_page["contentSecurityPolicy"] is None

    if mode == "safe-subdomains-fullreplay":
        # The full preview runs scripts, so the saved document must have a
        # different hostname from the host that issued the admin session.
        assert urlsplit(dangerous_page["finalUrl"]).hostname != urlsplit(login["finalUrl"]).hostname
        assert probe_results["own"]["ok"] is True
        assert probe_results["own"]["status"] == 200
        assert "ATTACKER_SECRET" in probe_results["own"]["sample"]
        assert probe_results["victim"]["ok"] is expected["victim_ok"]
        assert probe_results["admin"]["ok"] is expected["admin_ok"]
        assert probe_results["api"]["ok"] is expected["api_ok"]
        assert any("CORS policy" in text for text in console_texts)
    elif mode == "safe-onedomain-nojsreplay":
        # HttpOnly alone cannot stop same-origin scripts acting as the user.
        # Require the response sandbox itself, even outside a viewer iframe.
        assert urlsplit(dangerous_page["finalUrl"]).netloc == urlsplit(login["finalUrl"]).netloc
        assert dangerous_page["contentSecurityPolicy"] is not None
        directives = {part.strip() for part in dangerous_page["contentSecurityPolicy"].split(";")}
        assert {
            "sandbox",
            "script-src 'none'",
            "object-src 'none'",
            "form-action 'none'",
            "connect-src 'none'",
            "worker-src 'none'",
        } <= directives
        assert probe_results == {}
        assert "Dangerous Snapshot Fixture" in page_state["bodyText"]
        assert any("Blocked script execution" in text for text in console_texts)
    else:
        assert probe_results["own"]["ok"] is True
        assert probe_results["own"]["status"] == 200
        assert "ATTACKER_SECRET" in probe_results["own"]["sample"]
        assert probe_results["victim"]["ok"] is expected["victim_ok"]
        assert probe_results["victim"]["status"] == expected["victim_status"]
        assert "VICTIM_SECRET" in probe_results["victim"]["sample"]
        assert probe_results["admin"]["ok"] is expected["admin_ok"]
        assert probe_results["admin"]["status"] == expected["admin_status"]
        assert probe_results["api"]["ok"] is expected["api_ok"]
        assert probe_results["api"]["status"] == expected["api_status"]

        if mode == "unsafe-onedomain-noadmin":
            assert "control plane disabled" in probe_results["admin"]["sample"].lower()
            assert "control plane disabled" in probe_results["api"]["sample"].lower()
        elif mode == "danger-onedomain-fullreplay":
            assert probe_results["admin"]["title"].endswith(" | ArchiveBox")
            assert "swagger" in probe_results["api"]["sample"].lower()


@pytest.mark.django_db(transaction=True)
@pytest.mark.timeout(900)
def test_all_plugin_capture_preview_in_chrome(initialized_archive, browser_runtime, httpserver):
    """Run the Add page's capture selection once and view the same saved files in every mode."""
    from urllib.parse import quote

    from playwright.sync_api import expect, sync_playwright

    from archivebox.core.models import Snapshot
    from archivebox.core.routes_util import get_snapshot_subdomain
    from archivebox.tests.test_orm_helpers import public_snapshot, use_archivebox_db

    url, env, capture = capture_snapshot_page(initialized_archive, httpserver, browser_runtime)
    with use_archivebox_db(initialized_archive):
        snapshot = public_snapshot(Snapshot.objects.get(url=url))
        assert snapshot.status == Snapshot.StatusChoices.SEALED
        outputs = set(snapshot.archiveresult_set.filter(status="succeeded").values_list("plugin", flat=True))
        assert {"dom", "singlefile", "readability", "pdf", "screenshot", "archivewebpage", "responses", "wget"} <= outputs, capture.stdout
        detail = snapshot.get_absolute_url() + "/index.html"
        subdomain = get_snapshot_subdomain(str(snapshot.id))
        # An allowed link must work, so a 404 on every request cannot pass.
        directory = Path(snapshot.output_dir)
        documents = sorted(path.relative_to(directory) for path in directory.rglob("*.html") if path.is_file())
        assert {"dom", "readability", "singlefile", "responses", "wget"} <= {path.parts[0] for path in documents}
        private = Snapshot.objects.create(
            crawl=snapshot.crawl,
            url=httpserver.url_for("/notes.html"),
            permissions="private",
            status="sealed",
        )
        private.output_dir.mkdir(parents=True, exist_ok=True)
        other = private.output_dir / "notes.txt"
        other.write_text("Private notes")
        (directory / "local.html").symlink_to("dom/output.html")
        (directory / "outside.txt").symlink_to(os.path.relpath(other, directory))

    def check_units(frame, *, interactive):
        # The handler is self-contained. A missing external script must not
        # make an executable inline handler appear safely disabled.
        units = frame.locator("#units")
        expect(units).to_have_text("Metres")
        units.click()
        expect(units).to_have_text("Feet" if interactive else "Metres")

    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(executable_path=str(browser_runtime["chrome_binary"]), args=browser_runtime["chrome_args"])
        original = browser.new_page()
        original.goto(url)
        check_units(original, interactive=True)
        original.close()
        for mode in (
            "safe-onedomain-nojsreplay",
            "safe-subdomains-fullreplay",
            "auto",
            "unsafe-onedomain-noadmin",
            "danger-onedomain-fullreplay",
        ):
            port = get_free_port()
            base = f"http://archivebox.localhost:{port}"
            server = start_daemon_server(
                initialized_archive,
                port=port,
                daemonize=False,
                log_name=f"{mode}.log",
                env={**env, "BASE_URL": base, "BIND_ADDR": f"127.0.0.1:{port}", "SERVER_SECURITY_MODE": mode},
            )
            try:
                # A new context per mode keeps service workers and cookies independent.
                page = browser.new_page()
                messages = []
                page.on("console", lambda message: messages.append(message.text))
                index = page.goto(base + "/public/")
                assert index is not None and index.status == 200
                assert page.locator("metadata-marker").count() == 0
                web = urlsplit(page.url)
                # A direct snapshot URL can work while every link in the public index
                # points to a disabled route. Follow the actual saved title.
                page.locator("a.snapshot-title", has_text="Reading a tide table").click()
                expect(page.locator("#main-frame")).to_be_visible()
                if mode == "unsafe-onedomain-noadmin":
                    assert urlsplit(page.url).path == f"/snapshot/{snapshot.pk.hex}/"
                messages.clear()
                response = page.goto(f"{web.scheme}://{web.netloc}{detail}#dom")
                isolated = mode in ("auto", "safe-subdomains-fullreplay")
                scriptless = mode == "safe-onedomain-nojsreplay"
                if mode == "unsafe-onedomain-noadmin":
                    # /web/ belongs to the disabled control plane. This mode
                    # only exposes the public index and direct snapshot viewing.
                    assert response is not None and response.status == 403
                    for path in ("/admin/login/", "/api/v1/docs", "/add/"):
                        assert get_http_response(port, urlsplit(base).netloc, path).status_code == 403
                    live = page.main_frame
                    response = page.goto(f"{base}/snapshot/{snapshot.pk.hex}/dom/output.html")
                    assert response is not None and response.status == 200
                else:
                    assert response is not None and response.status == 200
                    main = page.frame_locator("#main-frame")
                    if not scriptless:
                        main = main.frame_locator("#document")
                    live = main.locator("body").element_handle().owner_frame()
                assert live is not None
                expect(live.locator("h1")).to_have_text("Reading a tide table")
                # The sandbox gives the saved page an opaque origin. Its
                # captured stylesheet must still apply without live network access.
                if scriptless:
                    expect(live.locator("h1")).to_have_css("color", "rgb(14, 77, 96)")
                assert (urlsplit(live.url).hostname == f"{subdomain}.archivebox.localhost") == isolated
                assert ("tide-table-loaded" in messages) == (not scriptless)
                check_units(live, interactive=not scriptless)
                root = live.url.split("/dom/")[0] + "/"
                # Exercise each actual HTML result in the viewer frame, including
                # nested mirror paths. A blanket download or empty preview fails.
                for document in documents:
                    rendered = live.goto(root + quote(document.as_posix()))
                    assert rendered is not None and rendered.status == 200, (mode, document)
                    expect(live.locator("body")).to_contain_text("A tide table lists")
                    assert live.locator("metadata-marker").count() == 0
                    if scriptless:
                        assert "script-src 'none'" in rendered.headers["content-security-policy"]
                        assert live.evaluate("self.origin") == "null"
                        # Article extractors can remove controls. Exercise every
                        # copy which kept one, including the raw HTTP response.
                        if live.locator("#units").count():
                            check_units(live, interactive=False)
                        assert "tide-table-loaded" not in messages
                    else:
                        assert "script-src 'none'" not in rendered.headers.get("content-security-policy", "")
                listing = page.goto(root + "?files=1")
                assert listing is not None and listing.status == 200
                expect(page.locator("body")).to_contain_text("dom")
                expect(page.locator("body")).not_to_contain_text("outside.txt")
                # Chromium resolves *.localhost internally. Playwright's separate
                # HTTP client uses system DNS, so make the raw requests over
                # loopback with the same virtual host as the browser.
                target = urlsplit(root)
                assert get_http_response(port, target.netloc, target.path + "outside.txt").status_code == 404
                local = get_http_response(port, target.netloc, target.path + "local.html?raw=1")
                assert local.status_code == 200
                assert "Reading a tide table" in local.text
                if scriptless:
                    policy = local.headers["content-security-policy"]
                    assert "sandbox;" in policy
                    for directive in ("script-src", "object-src", "form-action", "worker-src", "connect-src"):
                        assert f"{directive} 'none'" in policy
                    # Direct tab navigation and the source viewer's Preview
                    # button take different paths from the snapshot iframe.
                    wget = next(path for path in documents if path.parts[0] == "wget")
                    for query in ("", "?preview=1"):
                        direct = page.goto(root + quote(wget.as_posix()) + query)
                        assert direct is not None and direct.status == 200
                        assert "script-src 'none'" in direct.headers["content-security-policy"]
                        expect(page.locator("pre.archivebox-text-preview")).to_contain_text("onclick=")
                        expect(page.locator("#units")).to_have_count(0)
                        page.get_by_role("button", name="Article", exact=True).click()
                        frame = page.locator("iframe.document-preview")
                        expect(frame).to_have_attribute("sandbox", "")
                        preview = frame.element_handle().content_frame()
                        assert preview is not None
                        assert preview.evaluate("self.origin") == "null"
                        check_units(preview, interactive=False)
                        assert "tide-table-loaded" not in messages
                # ReplayWeb.page serves its documents inside the worker. Check
                # that response too, not just the outer Django viewer or files.
                with page.expect_response(
                    lambda response: (
                        "/_static/w/" in response.url and response.request.resource_type == "document" and not 300 <= response.status < 400
                    ),
                ) as document_response:
                    page.goto(root + "archivewebpage/archivewebpage.wacz?preview=1")
                document = document_response.value
                assert document.from_service_worker and document.ok
                recorded = document.frame
                button = recorded.get_by_role("button", name="Change caption")
                expect(button).to_be_visible()
                if scriptless:
                    policy = document.headers["content-security-policy"]
                    assert "sandbox allow-same-origin;" in policy
                    for directive in ("script-src", "object-src", "form-action", "worker-src", "connect-src"):
                        assert f"{directive} 'none'" in policy
                    # The native snapshot document stays passive. Require a
                    # working interactive copy with a separate opaque origin.
                    expect(recorded.locator("#caption")).to_have_text("Change caption")
                    player = page.locator('iframe[title="Archived page"]')
                    expect(player).to_have_attribute("sandbox", "allow-scripts")
                    interactive = player.element_handle().content_frame()
                    assert interactive is not None
                    assert interactive.evaluate("self.origin") == "null"
                    interactive.get_by_role("button", name="Change caption").click()
                    expect(interactive.locator("#caption")).to_have_text("Caption changed")
                    expect(recorded.locator("#caption")).to_have_text("Change caption")
                else:
                    button.click()
                    expect(recorded.locator("#caption")).to_have_text("Caption changed")
                page.close()
            finally:
                stop_archivebox_process(server)
        browser.close()


@pytest.mark.django_db(transaction=True)
@pytest.mark.timeout(600)
@pytest.mark.parametrize("page_kind", ["example", "text-only", "empty"])
def test_archivewebpage_wacz_preview_serves_real_capture_frame(
    initialized_archive: Path,
    browser_runtime,
    tmp_path: Path,
    httpserver,
    page_kind,
) -> None:
    from archivebox.core.models import Snapshot
    from archivebox.core.routes_util import get_snapshot_subdomain
    from archivebox.tests.test_orm_helpers import use_archivebox_db

    node_binary = Path(browser_runtime["node_binary"])
    node_target = node_binary.resolve(strict=True)
    node_version = subprocess.check_output([str(node_binary), "--version"], text=True).strip()

    def assert_browser_runtime_unchanged(stage):
        actual_target = node_binary.resolve(strict=True)
        actual_version = subprocess.check_output([str(node_binary), "--version"], text=True).strip()
        assert (actual_target, actual_version) == (node_target, node_version), (
            f"{stage} changed the browser runtime: {node_target} ({node_version}) -> {actual_target} ({actual_version})"
        )

    httpserver.expect_request("/text-only.html").respond_with_data(
        "<html><body>Archived plain body text</body></html>",
        content_type="text/html",
    )
    httpserver.expect_request("/empty.html").respond_with_data("<html><body></body></html>", content_type="text/html")
    url = "https://example.com" if page_kind == "example" else httpserver.url_for(f"/{page_kind}.html")
    expected_text = {"example": "This domain is for use in documentation examples", "text-only": "Archived plain body text", "empty": ""}[
        page_kind
    ]
    plugins = ",".join(all_capture_plugins())
    port = get_free_port()
    env = cli_env(
        BIND_ADDR=f"127.0.0.1:{port}",
        ALLOWED_HOSTS="*",
        PLUGINS=plugins,
        BASE_URL=f"http://archivebox.localhost:{port}",
        URL_ALLOWLIST="",
        PUBLIC_INDEX="True",
        PUBLIC_ADD_VIEW="True",
        SERVER_SECURITY_MODE="safe-subdomains-fullreplay",
        USE_CHROME="True",
        CHROME_BINARY=str(browser_runtime["chrome_binary"]),
        CHROME_HEADLESS="True",
        CHROME_SANDBOX="False",
        CHROME_ISOLATION="snapshot",
        SAVE_SCREENSHOT="True",
        ARCHIVEWEBPAGE_ENABLED="True",
        ARCHIVEWEBPAGE_TIMEOUT="90",
        TIMEOUT="90",
    )
    env["ABXPKG_LIB_DIR"] = str(browser_runtime["lib_dir"])
    env["NODE_PATH"] = str(browser_runtime["node_path"])
    env["NODE_MODULES_DIR"] = str(browser_runtime["node_modules_dir"])
    env["CHROMEWEBSTORE_EXTENSIONS_DIR"] = str(
        browser_runtime["lib_dir"] / "chromewebstore" / "extensions",
    )

    process = None
    capture_process = None
    try:
        install_result = run_archivebox_cmd(
            ["install", "archivewebpage"],
            cwd=initialized_archive,
            env=env,
            timeout=600,
        )
        assert install_result.returncode == 0, (
            f"archivebox install archivewebpage failed:\nSTDOUT:\n{install_result.stdout}\nSTDERR:\n{install_result.stderr}"
        )
        assert_browser_runtime_unchanged("archivebox install archivewebpage")

        process = start_daemon_server(
            initialized_archive,
            env=env,
            port=port,
            daemonize=False,
            log_name="archivewebpage_server.log",
        )
        get_http_response(port, host=f"archivebox.localhost:{port}", path="/")
        assert_browser_runtime_unchanged("archivebox server startup")
        # The recorder publishes its WACZ while other hooks are still running.
        # Require the recording within 120s and run the viewer concurrently
        # with cleanup. Both must finish within the capture + snapshot budget.
        capture_log = tmp_path / "wacz-capture.log"
        capture_deadline = time.monotonic() + 120
        snapshot_deadline = capture_deadline + 120
        with capture_log.open("w") as log:
            capture_process = run_archivebox_cmd(
                ["add", "--depth=0", "--max-urls=1", f"--plugins={plugins}", url],
                cwd=initialized_archive,
                env=env,
                stdout=log,
                stderr=subprocess.STDOUT,
                start_new_session=True,
                wait=False,
            )
        wait_for_log_pattern(capture_log, r"on_Snapshot__65_archivewebpage_stop\s+succeeded", timeout=capture_deadline - time.monotonic())
        # The loopback fixtures need a public copy, which must be made only
        # after all writers have closed. Public captures can be saved live.
        if urlsplit(url).hostname in {"localhost", "127.0.0.1"}:
            assert capture_process.wait(timeout=capture_deadline - time.monotonic()) == 0, capture_log.read_text()

        capture = _get_archivewebpage_capture(initialized_archive, url)
        snapshot_host = f"{get_snapshot_subdomain(capture['snapshot_id'])}.archivebox.localhost:{port}"
        detail = requests.get(
            f"http://127.0.0.1:{port}/{capture['snapshot_path']}/index.html",
            headers={"Host": f"web.archivebox.localhost:{port}"},
            timeout=10,
        )
        assert detail.status_code == 200
        assert f"http://{snapshot_host}/_card/{capture['result_id']}" in detail.text
        card = requests.get(
            f"http://127.0.0.1:{port}/_card/{capture['result_id']}",
            headers={"Host": snapshot_host},
            timeout=10,
        )
        assert card.status_code == 200
        assert "archivewebpage-thumbnail" in card.text
        assert f"http://web.archivebox.localhost:{port}" in card.headers["Content-Security-Policy"]
        detail_url = f"http://{snapshot_host}/#archivewebpage/archivewebpage.wacz"
        result = _run_wacz_preview_probe(initialized_archive, browser_runtime, detail_url, tmp_path, expected_text=expected_text)
        assert capture_process.wait(timeout=snapshot_deadline - time.monotonic()) == 0, capture_log.read_text()
        assert time.monotonic() <= snapshot_deadline
        assert_browser_runtime_unchanged("archivebox add")
        with use_archivebox_db(initialized_archive):
            assert Snapshot.objects.get(url=url).status == Snapshot.StatusChoices.SEALED
    finally:
        if capture_process is not None and capture_process.poll() is None:
            stop_archivebox_process(capture_process)
        if process is not None:
            stop_archivebox_process(process)

    assert result["status"] == 200
    assert result["downloads"] == [], json.dumps(result, indent=2)
    # The automatic tray and its shelf share a top card. The second browsing
    # context must not compete with the explicit snapshot on startup.
    startup_card_urls = result["startupCardUrls"]
    assert isinstance(startup_card_urls, list)
    assert len(startup_card_urls) == len(set(startup_card_urls)), startup_card_urls
    assert result["selectionState"] == {
        "preloadObserved": False,
        "coverPresent": False,
        "selectedPlugin": "archivewebpage",
        "screenshot": True,
    }, json.dumps(result, indent=2)
    assert isinstance(result["previewResult"], dict)
    assert result["previewResult"]["matched"], json.dumps(result, indent=2)
    assert "/archivewebpage/archivewebpage.wacz" in result["previewResult"]["previewUrl"]
    assert result["previewResult"]["matchedFrameUrl"] != result["finalUrl"]
    if page_kind != "example":
        assert result["previewResult"]["bodyChildren"] == 0, json.dumps(result, indent=2)
