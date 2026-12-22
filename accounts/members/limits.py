"""The design's rate limits, as allauth rate limits (settings.ACCOUNT_RATE_LIMITS), kept in the
shared cache. allauth's public consume() skips GET requests; a sign-up happens in the
provider's callback, which is a GET, so every limit here counts GETs too."""

import math

from allauth.core.internal import ratelimit as _impl
from django.core.cache import cache


def take(request, action, key=None, dry_run=False):
    """True when the action is within its limits (and, unless dry_run, counts it)."""
    return _impl.consume(request, app="allauth.account", action=action, key=key, dry_run=dry_run,
                         limit_get=True) is not None


def wait(request, action, key=None):
    """Whole seconds until the action is within its limits again (0 when it is): when the
    oldest count that keeps each full rate full runs out. Reads allauth's counts, changes none."""
    now, longest = _impl.time.time(), 0.0
    for rate in _impl.get_rates(app="allauth.account", action=action):
        cache_key = _impl.get_cache_key(request, app="allauth.account", action=action, rate=rate, key=key)
        history = [t for t in cache.get(cache_key, []) if t > now - rate.duration]  # newest first
        if len(history) >= rate.amount:
            longest = max(longest, history[rate.amount - 1] + rate.duration - now)
    return max(0, math.ceil(longest))


def in_words(seconds):
    """"in 3 hours", "in 12 minutes": when to try again, rounded up."""
    if seconds >= 3600:
        n, unit = math.ceil(seconds / 3600), "hour"
    else:
        n, unit = max(1, math.ceil(seconds / 60)), "minute"
    return "in %d %s%s" % (n, unit, "" if n == 1 else "s")
