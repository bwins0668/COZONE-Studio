"""Public original Tumblr posts; no reblogs, external links or long quota waits."""
from __future__ import annotations

from .gdl_runner import GDL_DAY
from .site_gdl import GdlSiteEngine, gdl_id


class TumblrEngine(GdlSiteEngine):
    name = "tumblr"
    category = "tumblr"

    directory = ("tumblr", "{blog_name}")
    caption = {"stem": GDL_DAY + "_" + gdl_id(), "title": "{title}", "text": "{body|caption|summary}",
               "author": "{blog_name}", "date": GDL_DAY, "url": "{post_url}"}

    def opts(self, spec):
        return {"reblogs": False, "external": False, "ratelimit": "abort", "pagination": "api",
                "access-token": False, "access-token-secret": False}  # never read gallery-dl's OAuth cache

    def run(self, spec, em):
        em.log("Tumblr 用的是 gallery-dl 的共享接口，容易被限流")
        return super().run(spec, em)
