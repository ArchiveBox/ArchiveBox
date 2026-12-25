from typing import TYPE_CHECKING, cast

if TYPE_CHECKING:
    import cProfile
    from collections.abc import AsyncGenerator, Iterator
    from django.http.response import HttpResponseBase
    from django.contrib.auth.models import UserManager


def require[T](value: T | None) -> T:
    """Assert a required intermediate result before using it in a test."""
    assert value is not None
    return value


def user_manager() -> "UserManager":
    # Django types get_user_model() as AbstractBaseUser, which lacks our user manager.
    from django.contrib.auth import get_user_model
    from django.contrib.auth.models import UserManager

    return cast(UserManager, get_user_model().objects)


def profile_stats(profile: "cProfile.Profile") -> dict[tuple[str, int, str], tuple[int, int, float, float, dict]]:
    import pstats

    # The public StatsProfile collapses distinct callers with the same function name.
    # These assertions need the original filename, line number and call counts.
    return getattr(pstats.Stats(profile), "stats")


def streaming_content(response: "HttpResponseBase") -> "Iterator[bytes]":
    from collections.abc import Iterator
    from django.http import StreamingHttpResponse

    assert isinstance(response, StreamingHttpResponse)
    chunks = response.streaming_content
    assert isinstance(chunks, Iterator)
    return chunks


def async_streaming_content(response: "HttpResponseBase") -> "AsyncGenerator[bytes]":
    from collections.abc import AsyncGenerator
    from django.http import StreamingHttpResponse

    assert isinstance(response, StreamingHttpResponse)
    chunks = response.streaming_content
    assert isinstance(chunks, AsyncGenerator)
    return chunks


def response_body(response: "HttpResponseBase") -> bytes:
    from django.http import HttpResponse

    return response.content if isinstance(response, HttpResponse) else b"".join(streaming_content(response))
