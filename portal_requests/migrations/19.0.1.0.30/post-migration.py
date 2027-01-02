def migrate(cr, version):
    """El grupo 0 (AICIA GENERAL) asigna libremente los roles de sus proyectos."""
    cr.execute("UPDATE portal_work_group SET free_roles = TRUE WHERE code = 'ET-0'")
