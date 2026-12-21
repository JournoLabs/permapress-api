import pytest

from permapress_api.auto_publish.site_migration.urls import ScopeRefusedError
from permapress_api.auto_publish.site_migration.urls import canonicalize
from permapress_api.auto_publish.site_migration.urls import in_scope
from permapress_api.auto_publish.site_migration.urls import refuse_out_of_scope
from permapress_api.auto_publish.site_migration.urls import scope_for
from permapress_api.auto_publish.site_migration.urls import site_label


@pytest.mark.parametrize(
    ("raw", "scope"),
    [
        ("example.com", "https://example.com/"),
        ("HTTPS://Example.substack.com", "https://example.substack.com/"),
        ("medium.com/@name", "https://medium.com/@name/"),
        ("http://example.com/blog/", "http://example.com/blog/"),
        ("https://example.com/blog", "https://example.com/blog/"),
        ("  example.com  ", "https://example.com/"),
    ],
)
def test_scope_for(raw, scope):
    assert scope_for(raw) == scope


def test_scope_for_refuses_other_schemes_and_bare_hosts():
    for raw in ("ftp://example.com", "localhost", "https://u:p@example.com/", ""):
        with pytest.raises(ScopeRefusedError) as exc:
            scope_for(raw)
        assert exc.value.reason


def test_in_scope_pairs_www_and_nothing_else():
    s = "https://example.com/"
    assert in_scope("http://www.example.com/a", s)
    assert in_scope("https://example.com/a", s)
    assert not in_scope("https://blog.example.com/a", s)
    assert not in_scope("https://example.com.evil.test/a", s)
    assert not in_scope("mailto:a@example.com", s)


def test_in_scope_from_a_www_scope_includes_the_bare_host():
    assert in_scope("https://example.com/a", "https://www.example.com/")


def test_in_scope_keeps_to_the_path_prefix():
    s = "https://medium.com/@name/"
    assert in_scope("https://medium.com/@name/post-1", s)
    assert in_scope("https://medium.com/@name", s)
    assert not in_scope("https://medium.com/@other/post-1", s)
    assert not in_scope("https://medium.com/@namesake/post-1", s)


def test_site_label():
    assert site_label("https://www.example.com/") == "example.com"
    assert site_label("https://medium.com/@name/") == "medium.com/@name"


def test_variants_of_one_post_canonicalize_alike():
    s = "https://example.com/"
    want = "https://example.com/a-post"
    for v in (
        "http://example.com/a-post/",
        "https://EXAMPLE.com/a-post#x",
        "https://www.example.com/a-post?utm_source=x&ref=y",
        "https://example.com/a-post/?fbclid=1",
    ):
        assert canonicalize(v, s) == want
    assert canonicalize("https://example.com/", s) == "https://example.com/"
    assert (
        canonicalize("https://example.com/p?id=3&utm_medium=m", s)
        == "https://example.com/p?id=3"
    )
    assert (
        canonicalize("https://example.com/p?b=2&a=1", s)
        == "https://example.com/p?b=2&a=1"
    )


def test_canonicalize_takes_the_scopes_host_spelling_and_scheme():
    assert (
        canonicalize("https://example.com/a", "http://www.example.com/")
        == "http://www.example.com/a"
    )


def test_page_canonical_wins_only_in_scope():
    s = "https://example.com/"
    assert (
        canonicalize("https://example.com/a-copy", s, "https://example.com/a/")
        == "https://example.com/a"
    )
    assert (
        canonicalize("https://example.com/a", s, "https://medium.com/@x/a")
        == "https://example.com/a"
    )


def test_refuse_out_of_scope_names_the_site():
    refuse_out_of_scope("https://example.com/a", "https://example.com/")
    with pytest.raises(ScopeRefusedError) as exc:
        refuse_out_of_scope("https://other.test/a", "https://www.example.com/")
    assert (
        exc.value.reason
        == "This isn't on example.com. A Re-publish reads the site you linked."
    )
