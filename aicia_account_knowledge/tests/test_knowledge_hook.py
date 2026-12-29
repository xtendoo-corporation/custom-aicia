from odoo.tests import TransactionCase, new_test_user, tagged

from odoo.addons.aicia_account_knowledge.hooks import (
    ARTICLE_NAME,
    SECTION_NAME,
    post_init_hook,
)


@tagged("post_install", "-at_install")
class TestKnowledgeHook(TransactionCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.articles = cls.env["knowledge.article"].with_context(active_test=False)
        # Se parte de cero también en bases donde el contenido ya existía.
        cls._find(ARTICLE_NAME).write({"name": "Artículo previo"})
        cls._find(SECTION_NAME).write({"name": "Sección previa"})

    @classmethod
    def _find(cls, name):
        return cls.articles.search([("name", "=", name)])

    def test_hook_creates_section_and_article(self):
        post_init_hook(self.env)

        section = self._find(SECTION_NAME)
        article = self._find(ARTICLE_NAME)
        admin = self.env.ref("base.user_admin")
        self.assertEqual(section.internal_permission, "read")
        self.assertEqual(section.article_member_ids.partner_id, admin.partner_id)
        self.assertEqual(section.article_member_ids.permission, "write")
        self.assertEqual(article.parent_id, section)
        self.assertTrue(article.body)

        user = new_test_user(self.env, "aicia_reader", groups="base.group_user")
        self.assertTrue(article.with_user(user).user_can_read)
        self.assertFalse(article.with_user(user).user_can_write)
        self.assertTrue(article.with_user(admin).user_can_write)

    def test_hook_is_idempotent(self):
        post_init_hook(self.env)
        section = self._find(SECTION_NAME)
        article = self._find(ARTICLE_NAME)

        post_init_hook(self.env)
        self.assertEqual(self._find(SECTION_NAME), section)
        self.assertEqual(self._find(ARTICLE_NAME), article)
        self.assertEqual(len(section), 1)
        self.assertEqual(len(article), 1)

    def test_hook_respects_existing_content(self):
        section = self.articles.create(
            {"name": SECTION_NAME, "internal_permission": "write"}
        )
        article = self.articles.create(
            {
                "name": ARTICLE_NAME,
                "parent_id": section.id,
                "body": "<p>Texto propio</p>",
            }
        )
        post_init_hook(self.env)
        self.assertEqual(self._find(SECTION_NAME), section)
        self.assertEqual(section.internal_permission, "write")
        self.assertFalse(section.article_member_ids)
        self.assertEqual(self._find(ARTICLE_NAME), article)
        self.assertEqual(article.body, "<p>Texto propio</p>")

    def test_hook_does_not_restore_archived_article(self):
        post_init_hook(self.env)
        article = self._find(ARTICLE_NAME)
        article.action_archive()
        post_init_hook(self.env)
        self.assertEqual(self._find(ARTICLE_NAME), article)
