"""UX-04：仅用 SQL 元数据预留图片比例，不接触原图文件。"""

from html.parser import HTMLParser
from uuid import uuid4

from django.contrib.auth import get_user_model
from django.contrib.auth.models import AnonymousUser
from django.db import connection
from django.test import RequestFactory, TestCase, override_settings
from django.test.utils import CaptureQueriesContext
from wagtail.blocks import StreamBlock, StreamValue
from wagtail.models import Collection, Page, PageViewRestriction, Site

from content_blocks.blocks.markdown import CustomMarkdownBlock
from content_blocks.blocks.media import CustomImageBlock, CustomMediaTextBlock
from content_blocks.blocks.structured import CustomStepBlock
from content_blocks.blocks.table import CustomTableBlock
from content_blocks.rendering.detail import build_detail_presentation
from content_blocks.rendering.images import load_image_dimensions, merge_image_dimensions, valid_image_dimensions
from media_library.models import CustomImage, MediaReferenceRecord, VisibilityChoices


class _ImageTags(HTMLParser):
    def __init__(self, source):
        super().__init__()
        self.images = []
        self.feed(source)
        self.close()

    def handle_starttag(self, tag, attrs):
        if tag == "img":
            self.images.append(dict(attrs))


@override_settings(MYBLOG_HTML_EMBED_PUBLIC_ENABLED=True)
class UX04ImageDimensionsTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        root = Page.get_first_root_node() or Page.add_root(title="Root", slug="root")
        cls.section = root.add_child(instance=Page(title="UX04 Site", slug="ux04-site"))
        cls.other_section = root.add_child(instance=Page(title="Other Site", slug="ux04-other"))
        cls.page = cls.section.add_child(instance=Page(title="UX04 Article", slug="article", live=False))
        Site.objects.create(hostname="ux04.test", port=80, root_page=cls.section)
        Site.objects.create(hostname="ux04-other.test", port=80, root_page=cls.other_section)
        cls.collection = Collection.get_first_root_node() or Collection.add_root(name="Root")

    def image(self, *, private=False, visibility=None, malformed_key=False):
        aid = uuid4()
        filename = (
            f"p/o/{uuid4().hex}/{uuid4().hex if malformed_key else aid.hex}.png"
            if private else f"original_images/{aid.hex}.png"
        )
        return CustomImage(
            public_id=aid, collection=self.collection, title="图片", file=filename,
            width=1200, height=800,
            visibility=visibility or (VisibilityChoices.RESTRICTED if private else VisibilityChoices.PUBLIC),
        )

    def request(self, host="ux04.test", *, user=None, preview=False):
        request = RequestFactory().get("/article/", HTTP_HOST=host)
        request.user = user if user is not None else AnonymousUser()
        request.is_preview = preview
        return request

    @staticmethod
    def markdown(image, alt="图例"):
        return f"![{alt}](asset://image/{image.public_id})"

    def render_detail(self, children, request):
        stream = StreamBlock([
            ("markdown", CustomMarkdownBlock()), ("table", CustomTableBlock()), ("image", CustomImageBlock()),
        ])
        self.page.body = StreamValue(stream, children)
        return build_detail_presentation(self.page, request)["rendered_body_html"]

    def assert_size(self, attrs, width, height, kind=None):
        self.assertEqual(attrs.get("width"), str(width) if width is not None else None)
        self.assertEqual(attrs.get("height"), str(height) if height is not None else None)
        class_names = set(attrs.get("class", "").split())
        self.assertEqual(class_names & {"cb-img-intrinsic", "cb-img-derived"}, {kind} if kind else set())
        self.assertEqual(attrs.get("loading"), "lazy")
        self.assertEqual(attrs.get("decoding"), "async")

    def test_129_images_across_markdown_and_table_use_one_image_query(self):
        assets = CustomImage.objects.bulk_create([self.image() for _ in range(129)])
        table = {"table_data": {"rows": [[self.markdown(image)] for image in assets[96:]]}}
        duplicate_table = {"table_data": {"rows": [[self.markdown(assets[0])]]}}
        request = self.request(preview=True)
        image_table = connection.ops.quote_name(CustomImage._meta.db_table)
        for children, count in (
            ([("markdown", self.markdown(assets[0]))], 1),
            ([
                ("markdown", "\n\n".join(self.markdown(image) for image in assets[:48])),
                ("markdown", "\n\n".join(self.markdown(image) for image in assets[48:96])),
                ("table", table),
            ], 129),
            ([("markdown", self.markdown(assets[0])), ("table", duplicate_table)], 2),
        ):
            with self.subTest(count=count):
                with CaptureQueriesContext(connection) as queries:
                    result = self.render_detail(children, request)
                asset_queries = [item["sql"] for item in queries if image_table in item["sql"]]
                self.assertEqual(len(asset_queries), 1, asset_queries)
                if count == 2:
                    self.assertEqual(asset_queries[0].replace("-", "").count(assets[0].public_id.hex), 1)
                tags = _ImageTags(result).images
                self.assertEqual(len(tags), count)
                for attrs in tags:
                    self.assert_size(attrs, 1200, 800, "cb-img-intrinsic")

    def test_standalone_markdown_queries_once_unless_explicit_mapping_is_supplied(self):
        asset = CustomImage.objects.bulk_create([self.image()])[0]
        value = "\n\n".join(self.markdown(asset, alt) for alt in (
            "原图", "按宽|360", "按高|h=240", "百分比|50%", "全宽|full", "显式|320x200",
        ))
        block = CustomMarkdownBlock()
        with self.assertNumQueries(1):
            result = block.render_clean(value).html
        tags = _ImageTags(result).images
        self.assertEqual(len(tags), 6)
        for attrs, expected in zip(tags, [
            (1200, 800, "cb-img-intrinsic"),
            (360, 240, "cb-img-derived"),
            (360, 240, "cb-img-derived"),
            (1200, 800, "cb-img-intrinsic"),
            (1200, 800, "cb-img-intrinsic"),
            (320, 200, None),
        ], strict=True):
            self.assert_size(attrs, *expected)
        self.assertIn("cb-img-w-50", result)
        self.assertIn("cb-img-w-100", result)
        self.assertEqual(tags[-1]["alt"], "显式")

        with self.assertNumQueries(0):
            empty = block.render_clean(self.markdown(asset), context={"image_dimensions": {}}).html
        self.assert_size(_ImageTags(empty).images[0], None, None)

    def test_table_markdown_and_html_images_reuse_the_same_mapping(self):
        asset = CustomImage.objects.bulk_create([self.image()])[0]
        src = f"/media-gateway/image/{asset.public_id}/"
        table_value = {"table_data": {"rows": [[self.markdown(asset, "尺寸|320x200"), {
            "value": f'<img src="{src}" alt="比例|50%" class="cb-img-derived">',
        }]]}}
        with self.assertNumQueries(1):
            table = CustomTableBlock().render_clean(table_value).html
        first, second = _ImageTags(table).images
        self.assert_size(first, 320, 200)
        self.assert_size(second, 1200, 800, "cb-img-intrinsic")
        self.assertIn("cb-img-w-50", second["class"].split())

        value = "| 图例 |\n| --- |\n| " + self.markdown(asset, "图例|360") + " |"
        with self.assertNumQueries(1):
            markdown_table = CustomMarkdownBlock().render_clean(value).html
        self.assertIn("<table", markdown_table)
        self.assert_size(_ImageTags(markdown_table).images[0], 360, 240, "cb-img-derived")

    def test_chooser_blocks_reuse_their_image_instance_without_sql(self):
        asset = CustomImage.objects.bulk_create([self.image()])[0]
        for block, value in (
            (CustomImageBlock(), {"image": asset}),
            (CustomMediaTextBlock(), {"image": asset, "body": ""}),
            (CustomStepBlock(), {"image": asset, "title": "三个三角形"}),
        ):
            with self.subTest(block=block.type_name), self.assertNumQueries(0):
                output = block.render_clean(value).html
                self.assert_size(_ImageTags(output).images[0], 1200, 800, "cb-img-intrinsic")

    def test_invalid_or_unavailable_dimensions_and_forged_image_class(self):
        public, zero, restricted = CustomImage.objects.bulk_create([
            self.image(), self.image(), self.image(visibility=VisibilityChoices.RESTRICTED),
        ])
        CustomImage.objects.filter(pk=zero.pk).update(height=0)
        missing = self.image()
        value = "\n\n".join([
            self.markdown(public), self.markdown(zero), self.markdown(restricted), self.markdown(missing),
            f'<img src="https://example.test/a.png" data-asset-id="{public.public_id}" '
            'class="cb-img-intrinsic cb-img-derived">',
            '<img src="https://example.test/b.png" '
            'class="cb-img-intrinsic cb-img-derived" width="0" height="-80" loading="eager">',
        ])
        result = CustomMarkdownBlock().render_clean(value).html
        tags = _ImageTags(result).images
        self.assertEqual(len(tags), 6)
        self.assert_size(tags[0], 1200, 800, "cb-img-intrinsic")
        for attrs in tags[1:]:
            self.assert_size(attrs, None, None)
        for invalid in (None, 0, -80, True, "20px", 2.5):
            with self.subTest(invalid=invalid):
                self.assertIsNone(valid_image_dimensions(invalid, 800))
        self.assertEqual(
            merge_image_dimensions({"width": "360"}, (10_000, 1)),
            {"width": "360", "height": "1", "class": "cb-img-derived"},
        )

    def test_private_publication_permission_queries_are_also_batched(self):
        private_images = CustomImage.objects.bulk_create([self.image(private=True) for _ in range(12)])
        revision = self.page.save_revision()
        revision.publish()
        MediaReferenceRecord.objects.bulk_create([
            MediaReferenceRecord(
                asset_type="image", asset_id=image.public_id, page_id=self.page.pk, revision_id=revision.pk,
            )
            for image in private_images
        ])
        query_counts = []
        for images in (private_images[:1], private_images):
            request = self.request()
            with CaptureQueriesContext(connection) as queries:
                dimensions = load_image_dimensions([image.public_id for image in images], context={"request": request})
            self.assertEqual(set(dimensions), {str(image.public_id) for image in images})
            query_counts.append(len(queries))
        self.assertEqual(*query_counts)

    def test_private_original_visibility_uses_site_live_revision_and_preview_authority(self):
        public, private, invalid = CustomImage.objects.bulk_create([
            self.image(), self.image(private=True, visibility=VisibilityChoices.PUBLIC),
            self.image(private=True, malformed_key=True, visibility=VisibilityChoices.PUBLIC),
        ])
        ids = [public.public_id, private.public_id, invalid.public_id]
        public_only = {str(public.public_id): (1200, 800)}
        with_private = {**public_only, str(private.public_id): (1200, 800)}
        admin = get_user_model().objects.create_superuser(username="ux04-admin")
        editor = get_user_model().objects.create_user(username="ux04-staff", is_staff=True)
        revision = self.page.save_revision()
        MediaReferenceRecord.objects.create(
            asset_type="image", asset_id=private.public_id, page_id=self.page.pk, revision_id=revision.pk,
        )

        def lookup(request):
            return load_image_dimensions(ids, context={"request": request, "page": self.page})

        self.assertEqual(lookup(None), public_only)
        self.assertEqual(lookup(self.request()), public_only)
        self.assertEqual(lookup(self.request(user=editor, preview=True)), public_only)
        self.assertEqual(lookup(self.request(user=admin)), public_only)
        self.assertEqual(lookup(self.request(user=admin, preview=True)), with_private)
        self.assertEqual(lookup(self.request("ux04-other.test", user=admin, preview=True)), public_only)
        for user, preview, dimensions in ((editor, True, False), (admin, True, True)):
            result = self.render_detail([
                ("markdown", self.markdown(private)), ("image", {"image": private}),
            ], self.request(user=user, preview=preview))
            self.assertEqual(len(_ImageTags(result).images), 2)
            for attrs in _ImageTags(result).images:
                expected = (1200, 800, "cb-img-intrinsic") if dimensions else (None, None, None)
                self.assert_size(attrs, *expected)

        revision.publish()
        self.page.refresh_from_db()
        self.assertEqual(lookup(self.request()), with_private)
        self.assertEqual(lookup(self.request("ux04-other.test")), public_only)
        self.assertEqual(lookup(self.request("ux04.test:81")), public_only)
        with override_settings(MYBLOG_HTML_EMBED_PUBLIC_ENABLED=False):
            self.assertEqual(lookup(self.request()), public_only)

        new_revision = self.page.save_revision()
        new_revision.publish()  # 已发布版本已不再引用原图，历史引用不能解封。
        self.assertEqual(lookup(self.request()), public_only)
        MediaReferenceRecord.objects.create(
            asset_type="image", asset_id=private.public_id, page_id=self.page.pk, revision_id=new_revision.pk,
        )
        self.assertEqual(lookup(self.request()), with_private)
        PageViewRestriction.objects.create(
            page=self.section, restriction_type=PageViewRestriction.PASSWORD, password="unused",
        )
        self.assertEqual(lookup(self.request()), public_only)
