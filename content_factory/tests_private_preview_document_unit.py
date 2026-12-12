"""Private SSR article previews retain their rendered copy in an opaque sandbox."""
from unittest.mock import patch
from types import SimpleNamespace
from urllib.parse import urlparse, parse_qs

from bs4 import BeautifulSoup
from django.http import HttpResponse
from django.test import RequestFactory, SimpleTestCase

from .article_preview_lease import ArticlePreviewLeaseProxyView, ArticlePreviewLeaseView, read_only_article_document
from .article_preview_stream import read_only_routed_document
from .vibe_marketing_views import VibeMarketingRunLivePreviewProxyView


class PrivatePreviewDocumentTests(SimpleTestCase):
    def article(self):
        return b'''<!doctype html><html><head>
          <link rel="stylesheet" href="/assets/article.css">
          <script data-content-factory-inspector="true">window.inspectorReady=true</script>
          <script type="application/ld+json">{"headline":"Saved article"}</script>
          <script>sessionStorage.getItem('theme')</script>
          <script src="/assets/analytics.js"></script>
          </head><body><article data-cf-component-id="article">
          <h1>Saved article</h1><p data-cf-review-field="paragraph-1">Exact saved copy.</p>
          <img src="/assets/hero.png" alt="A pilot checklist" onload="document.cookie='seen=1'">
          <a href="/events">Compare the checklist with peers</a></article>
          <script type="module">hydrateRoot(document, siteRouter())</script></body></html>'''

    def test_ssr_copy_assets_inspector_and_structured_data_survive_without_site_runtime(self):
        result = read_only_article_document(self.article())
        document = BeautifulSoup(result, 'html.parser')
        self.assertEqual(document.find('h1').get_text(), 'Saved article')
        self.assertEqual(document.select_one('[data-cf-review-field]').get_text(), 'Exact saved copy.')
        self.assertEqual(document.find('img')['src'], '/assets/hero.png')
        self.assertEqual(document.find('a')['href'], '/events')
        self.assertEqual(document.find('link')['href'], '/assets/article.css')
        self.assertEqual(len(document.find_all('script')), 2)
        self.assertIsNotNone(document.select_one('script[data-content-factory-inspector=true]'))
        self.assertIsNotNone(document.select_one('script[type="application/ld+json"]'))
        for runtime in (b'sessionStorage', b'analytics.js', b'hydrateRoot', b'onload'):
            self.assertNotIn(runtime, result)

    def test_non_article_and_non_utf8_documents_are_unchanged(self):
        for body in (b'<main id="app"></main><script src="app.js"></script>', b'\xff'):
            self.assertEqual(read_only_article_document(body), body)

    @patch.object(ArticlePreviewLeaseProxyView, '_proxy')
    def test_streamed_article_is_visible_in_the_sandbox_on_every_open(self, proxy):
        page = b'''<html><body><header>Brand</header><main><!--$?--><template id="B:0"></template>
          <div style="min-height:100vh"><!--$--><p>Loading</p><!--/$--></div><!--/$--></main>
          <footer>Footer</footer><div hidden id="S:0"><article><h1>Saved title</h1>
          <!--$?--><template id="B:1"></template><i>Loading section</i><!--/$-->
          <p><template id="P:2"></template></p></article></div>
          <div hidden id="S:1"><h2>Saved heading</h2></div>
          <div hidden id="S:2"><b data-cf-review-field="copy">Saved paragraph</b></div>
          <script>$RC=function(a,b){};$RC("B:0","S:0")</script>
          <script>$RS("S:2","P:2");$RC("B:1","S:1");</script>
          <script data-content-factory-inspector="true">listen()</script></body></html>'''
        proxy.side_effect = lambda *args: HttpResponse(page, content_type='text/html')
        for grant in ('first-grant', 'later-grant'):
            response = ArticlePreviewLeaseProxyView().get(RequestFactory().get('/preview'), 'draft-1', token=grant)
            doc = BeautifulSoup(response.content, 'html.parser')
            self.assertEqual(doc.select_one('main > article > h1').get_text(), 'Saved title')
            self.assertEqual(doc.select_one('main > article > h2').get_text(), 'Saved heading')
            self.assertEqual(doc.select_one('main article p [data-cf-review-field]').get_text(), 'Saved paragraph')
            self.assertNotIn('Loading', doc.get_text())
            self.assertEqual([s.string for s in doc.find_all('script')], ['listen()'])
            self.assertIn('sandbox allow-scripts', response['Content-Security-Policy'])

    def test_unfinished_boundaries_and_unrelated_hidden_content_are_preserved(self):
        page = b'''<article><main><!--$?--><template id="B:0"></template>Fallback<!--/$-->
          <!--$?--><template id="B:1"></template>Still loading</main></article>
          <div hidden id="S:0">Unconfirmed</div><div hidden id="S:1">Incomplete</div>
          <script type="application/json">"$RC(\\"B:0\\",\\"S:0\\")"</script>
          <script>$RC("B:1","S:1")</script>'''
        doc = BeautifulSoup(read_only_article_document(page), 'html.parser')
        self.assertEqual(len(doc.select('main template')), 2)
        self.assertEqual(len(doc.select('div[hidden]')), 2)
        self.assertIn('Fallback', doc.main.get_text())
        self.assertNotIn('Unconfirmed', doc.main.get_text())

    def test_authorized_grant_explicitly_enables_the_comment_inspector(self):
        run = SimpleNamespace(run_id='draft-1', organization_id=7, domain='company.test',
            run_request={'delivery_mode': 'content_only', 'delivery_mode_confirmed': True})
        context = SimpleNamespace(organization=SimpleNamespace(id=7, domain=run.domain),
            company=SimpleNamespace(membership_policy=0))
        request = SimpleNamespace(data={}, build_absolute_uri=lambda path: 'https://api.example' + path)
        with patch('content_factory.website_views._context', return_value=(context, object(), None)), \
                patch('workflow_runs.models.ContentFactoryRun.objects.filter') as runs, \
                patch('content_factory.article_preview_lease.views._resolve_context_or_response', return_value=(context, None)), \
                patch('content_factory.article_preview_lease.views.get_object_or_404', return_value=run), \
                patch('content_factory.article_preview_recovery.readable', return_value=None):
            runs.return_value.first.return_value = run
            response = ArticlePreviewLeaseView().post(request, run.run_id)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(parse_qs(urlparse(response.data['url']).query), {'cfInspector': ['1']})
        self.assertEqual(response.data['expiresIn'], 900)

    @patch.object(ArticlePreviewLeaseProxyView, '_proxy')
    def test_private_proxy_retains_sandbox_and_does_not_grant_same_origin(self, proxy):
        proxy.return_value = HttpResponse(self.article(), content_type='text/html')
        response = ArticlePreviewLeaseProxyView().get(RequestFactory().get('/preview'),
            'draft-1', token='synthetic-grant')
        self.assertIn(b'Exact saved copy.', response.content)
        self.assertNotIn(b'hydrateRoot', response.content)
        self.assertIn('sandbox allow-scripts', response['Content-Security-Policy'])
        self.assertNotIn('allow-same-origin', response['Content-Security-Policy'])
        self.assertEqual(response['Referrer-Policy'], 'no-referrer')
        self.assertEqual(response['Cache-Control'], 'private, no-store')


class RoutedPreviewDocumentTests(SimpleTestCase):
    """A page whose router reads the browser address is shown as the server rendered it.

    mlai.au, 9 December 2026: the phone app loaded the hosted setup preview through the proxy, the
    site's React Router started at the proxy path, asked the API for /__manifest, got a 404 and
    replaced the articles page with the site's own error screen.
    """

    PROXY = "/api/v1/vibe-marketing/runs/setup-1/live-preview/proxy"

    def listing(self, context='window.__reactRouterContext = {"basename":"/","routeDiscovery":{"mode":"lazy",'
                              '"manifestPath":"/__manifest"},"ssr":true,"isSpaMode":false};'):
        # mlai.au's articles page as its server sends it: no <article> element, a router boot script.
        cards = "".join(f'<li><a href="/articles/featured/post-{n}">Article {n}</a></li>' for n in range(4))
        return (
            '<!doctype html><html><head><link rel="stylesheet" href="/assets/root-9f3c.css">'
            '<link rel="modulepreload" href="/assets/entry.client-5b1e.js">'
            '<script data-content-factory-inspector="true">listen()</script>'
            '<script type="application/ld+json">{"@type":"Blog"}</script></head><body>'
            f'<main><h1>Writing on AI</h1><ul>{cards}</ul><img src="/assets/hero-12ab.png" alt="" onload="track()"></main>'
            f"<script>{context}</script>"
            '<script type="module" async>import "/assets/manifest-77aa.js";import("/assets/entry.client-5b1e.js");</script>'
            "</body></html>").encode()

    def static_site(self):
        # A hand-built page that takes its styles from a script. Without it the page is unstyled.
        return (b'<!doctype html><html><head><script src="https://cdn.tailwindcss.com"></script></head>'
                b'<body><main class="p-8"><h1>Articles</h1><a href="/articles/first.html">First</a></main>'
                b"<script>document.querySelector('h1').dataset.ready = '1'</script></body></html>")

    def test_a_server_rendered_router_page_keeps_its_content_and_loses_its_scripts(self):
        for context in ('window.__reactRouterContext = {"ssr":true,"isSpaMode":false};',
                        'window.__remixContext = {"basename":"/","isSpaMode":false,"state":{}};'):
            document = BeautifulSoup(read_only_routed_document(self.listing(context)), "html.parser")
            self.assertEqual(document.find("h1").get_text(), "Writing on AI")
            self.assertEqual(len(document.select("main li a")), 4)
            self.assertEqual(document.find("link", rel="stylesheet")["href"], "/assets/root-9f3c.css")
            self.assertEqual([script.get("type") or "inspector" for script in document.find_all("script")],
                             ["inspector", "application/ld+json"])
            self.assertNotIn("onload", document.find("img").attrs)
        # The article rule alone never covered this page: it has no <article> element.
        self.assertEqual(read_only_article_document(self.listing()), self.listing())

    def test_every_other_page_keeps_its_scripts(self):
        spa = self.listing('window.__reactRouterContext = {"ssr":false,"isSpaMode":true};')
        mention = b"<html><body><p>Docs about window.__reactRouterContext for readers.</p><script src=a.js></script></body></html>"
        for body in (self.static_site(), spa, mention, b'<div id="root"></div><script src="app.js"></script>',
                     b"\xff __reactRouterContext"):
            self.assertEqual(read_only_routed_document(body), body)

    def proxied(self, body, view=None, **call):
        remote = SimpleNamespace(status_code=200, content=body, headers={"Content-Type": "text/html; charset=utf-8"})
        view = view or VibeMarketingRunLivePreviewProxyView()
        request = RequestFactory().get("/preview", {"cfInspector": "1"})
        with (patch.object(view, "_resolve_run", return_value=(None, SimpleNamespace(workflow="article_system_setup"), None)),
              patch("content_factory.vibe_marketing_views._content_factory_remote_config",
                    return_value={"enabled": True, "base_url": "http://content-factory.test"}),
              patch("content_factory.vibe_marketing_views._content_factory_headers", return_value={}),
              patch("content_factory.vibe_marketing_views.http_client.request", return_value=remote)):
            response = view.get(request, "setup-1", **call) if call else view._proxy(request, "setup-1", "articles")
        self.assertEqual(response.status_code, 200)
        return response.content.decode()

    def test_the_proxy_the_phone_app_loads_never_starts_the_site_router(self):
        text = self.proxied(self.listing())
        self.assertNotIn('type="module"', text)
        for runtime in ("import(", "__reactRouterContext", "manifest-77aa", "onload"):
            self.assertNotIn(runtime, text)
        self.assertIn("listen()", text)
        self.assertIn(f'href="{self.PROXY}/assets/root-9f3c.css"', text)
        self.assertIn(f'src="{self.PROXY}/assets/hero-12ab.png"', text)
        self.assertIn("Article 3", text)
        # A page with no such router goes through as it does today.
        self.assertIn("cdn.tailwindcss.com", self.proxied(self.static_site()))
        self.assertIn("dataset.ready", self.proxied(self.static_site()))

    def test_the_read_only_grant_shows_the_same_page_the_same_way(self):
        text = self.proxied(self.listing(), ArticlePreviewLeaseProxyView(), token="grant", proxy_path="articles")
        self.assertNotIn("import(", text)
        self.assertNotIn("__reactRouterContext", text)
        self.assertIn("listen()", text)
        self.assertIn('href="/api/v1/vibe-marketing/article-preview/grant/setup-1/assets/root-9f3c.css"', text)
