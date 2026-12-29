def ensure_employee_debt_account(env):
    """Cuenta 465 de la compañía activa: el plan contable genérico de los
    tests no la trae; el español, sí."""
    Account = env['account.account'].sudo()
    account = Account.search([
        *Account._check_company_domain(env.company),
        ('code', '=like', '465%'),
        ('account_type', '=', 'liability_payable'),
    ], order='code', limit=1)
    return account or Account.create({
        'name': 'Remuneraciones pendientes de pago',
        'code': '465000',
        'account_type': 'liability_payable',
        'company_ids': [(6, 0, env.company.ids)],
    })
