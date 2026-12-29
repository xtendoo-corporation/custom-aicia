from odoo import Command
from odoo.tools import file_open

SECTION_NAME = "Preguntas de Contabilidad y Administración"
ARTICLE_NAME = (
    "Pagar a un jefe de equipo una factura de proveedor que ha adelantado (remesa SEPA)"
)
ARTICLE_BODY_PATH = "aicia_account_knowledge/data/reembolso_jefe_equipo.html"


def post_init_hook(env):
    section = _get_or_create_section(env)
    _create_article_if_missing(env, section)


def _get_or_create_section(env):
    articles = env["knowledge.article"].sudo()
    section = articles.search(
        [
            ("name", "=", SECTION_NAME),
            ("parent_id", "=", False),
            ("is_template", "=", False),
        ],
        order="id",
        limit=1,
    )
    return section or articles.create(
        {
            "name": SECTION_NAME,
            "internal_permission": "read",
            "is_article_visible_by_everyone": True,
            "article_member_ids": [
                Command.create(
                    {
                        "partner_id": env.ref("base.user_admin").partner_id.id,
                        "permission": "write",
                    }
                )
            ],
        }
    )


def _create_article_if_missing(env, section):
    articles = env["knowledge.article"].sudo()
    # Un artículo archivado también cuenta: alguien decidió retirarlo.
    if articles.with_context(active_test=False).search_count(
        [("name", "=", ARTICLE_NAME), ("is_template", "=", False)], limit=1
    ):
        return
    with file_open(ARTICLE_BODY_PATH) as body_file:
        body = body_file.read()
    articles.create({"name": ARTICLE_NAME, "parent_id": section.id, "body": body})
