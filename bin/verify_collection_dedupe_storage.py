"""Acceptance check for a newly initialized disposable collection on symlink-only storage."""

import asyncio
import os

os.environ.setdefault("DJANGO_SETTINGS_MODULE", "archivebox.core.settings")
import django


def main():
    django.setup()
    from django.test import RequestFactory
    from django.http import Http404
    from archivebox.workers.runner import CrawlRunner
    from archivebox.crawls.models import Crawl
    from archivebox.core.models import Snapshot
    from archivebox.misc.serve_static import serve_static_with_byterange_support

    def capture(name):
        url = "https://example.org/" + name
        c = Crawl.objects.create(urls=url, config={"PLUGINS": "hashes", "HASHES_COLLECTION_DEDUP": True})
        s = Snapshot.objects.create(crawl=c, url=url, permissions="public", config={"PERMISSIONS": "public"})
        d = s.output_dir / "download"
        d.mkdir(parents=True)
        (d / "note.txt").write_bytes(b"intended")
        (d / "other.txt").write_bytes(b"unrelated")
        asyncio.run(CrawlRunner(c).run())
        return s

    if Snapshot.objects.exists():
        raise ValueError("Run the storage check in an empty disposable collection")
    a = capture("first")
    b = capture("second")
    link = b.output_dir / "download/note.txt"
    backing = a.output_dir / "download/note.txt"
    if link.is_symlink() or link.samefile(backing):
        raise AssertionError("Expected an independent capture")

    def read():
        r = serve_static_with_byterange_support(RequestFactory().get("/download/note.txt?raw=1"), "download/note.txt", b.output_dir)
        try:
            if not r.streaming:
                raise AssertionError(f"Unexpected snapshot status {r.status_code}")
            return b"".join(r)
        finally:
            r.close()

    if read() != b"intended":
        raise AssertionError("Incorrect retained bytes")
    # Preserve the independent capture while exercising legacy alias snapshot.
    retained = link.with_suffix(".retained")
    link.rename(retained)
    link.symlink_to(os.path.relpath(backing, link.parent))
    if read() != b"intended":
        raise AssertionError("Matching alias failed")
    unarchived = a.output_dir / "download/private.txt"
    unarchived.write_bytes(b"unarchived")
    for target in (a.output_dir / "download/other.txt", unarchived):
        link.unlink()
        link.symlink_to(os.path.relpath(target, link.parent))
        try:
            read()
        except Http404:
            continue
        raise AssertionError(f"Unexpected alias target accepted: {target}")
    os.replace(retained, link)
    source_id = a.pk
    a.delete()
    if Snapshot.objects.filter(pk=source_id).exists() or backing.exists():
        raise AssertionError("Original snapshot was not deleted")
    if read() != b"intended":
        raise AssertionError("Retained bytes changed after deletion")
    print("Independent bytes survived purge; legacy symlink snapshot checks passed")


if __name__ == "__main__":
    main()
