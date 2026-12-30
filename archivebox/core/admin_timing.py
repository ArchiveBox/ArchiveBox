"""Exclude embedded lists whose rendering belongs to the parent page."""

from functools import wraps

from django_admin_timing import timed_admin_view as measure_view


def timed_admin_view(view):
    measured = measure_view(view)

    @wraps(view)
    def dispatch(self, request, *args, **kwargs):
        if request.GET.get("_embedded") == "crawl":
            return view(self, request, *args, **kwargs)
        return measured(self, request, *args, **kwargs)

    return dispatch
