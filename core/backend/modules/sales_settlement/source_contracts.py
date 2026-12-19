"""Channel-independent customer statement observation contract."""
from backend.modules.platform.agent_runtime.public import record_spec
from dataclasses import replace


def customer_statement_spec(*, agents, owner_schema_enricher=None):
    from .statement_reconciliation import read_customer_statement_context

    def enrich(spec, schema):
        if owner_schema_enricher is not None:
            schema = owner_schema_enricher(spec, schema)
        schema["properties"]["owner_context"] = {"type": "object"}
        return schema

    spec = record_spec(
        'customer_statement',
        agents=agents,
        facts={'type': 'object',
         'additionalProperties': False,
         'properties': {'message_date': {'type': ['string', 'null']},
                        'subject': {'type': ['string', 'null']},
                        'sender': {'type': ['string', 'null']},
                        'summary': {'type': ['string', 'null']},
                        'requires_reply': {'type': ['boolean', 'null']},
                        'attachment_refs': {'type': 'array', 'items': {'type': 'string'}},
                        'notes': {'type': ['string', 'null']}},
         'required': ['message_date',
                      'subject',
                      'sender',
                      'summary',
                      'requires_reply',
                      'attachment_refs',
                      'notes']},
        identity=('message_date', 'subject'),
        owner_schema_enricher=enrich,
        owner_case_context_reader=read_customer_statement_context,
        compiler='mail_context',
        owner=None,
        effect='context',
        description='客户对账单和月度台账：只用来核对已有订单和未结清状态；里面的历史发货、货款、收款行不是新交易，不逐行入账，空值不当零。',
    )
    return replace(spec, review_risks=(*spec.review_risks, 'owner_lifecycle_conflict'))
