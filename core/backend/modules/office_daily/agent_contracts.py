from copy import deepcopy
from hashlib import sha256
from pathlib import Path
from backend.modules.platform.agent_runtime.public import array_schema as _array, strict_object_schema as _strict_object, extend_object_schema as _extend_schema_object, extend_array_item_schema as _extend_schema_array_items

"""Observation contracts contributed by this existing business module."""

from backend.modules.platform.agent_runtime.public import record_spec as _spec
from backend.modules.platform.agent_runtime.public import AgentContribution, AgentRole

def agent_contracts(*, identifier_grammar) -> AgentContribution:
    return AgentContribution(
        module_id='office_daily',
        deterministic_source_hashes=(("semantic_normalization.py", sha256((Path(__file__).parent / "semantic_normalization.py").read_bytes()).hexdigest()),),
        roles=(),
        records=(
            _spec(
                'office_daily_report',
                agents=('trade-ledger-agent',),
                facts={'type': 'object',
                 'additionalProperties': False,
                 'properties': {'business_date': {'type': ['string', 'null'], 'description': '原图上看得到的日期才填，没写或看不清留空'},
                                'page_title': {'type': ['string', 'null'], 'description': '只写页面标题，不写正文内容'},
                                'notes': {'type': ['string', 'null']}},
                 'required': ['business_date', 'page_title', 'notes']},
                identity=('business_date', 'page_title'),
                owner_schema_enricher=enrich_owner_schema,
                compiler='office_daily',
                owner='office_daily_report',
                effect='write',
                description='销售群办公室日报归档；标题仅做一次页面级验证。',
                required=('page_title',),
                context=('fetch_source_evidence',),
                risks=('visual_value_unreadable', 'visual_value_conflict', 'source_text_conflict', 'source_required_field_missing'),
            ),
        ),
    )


SERVER_TEXT = {'type': ['string', 'null']}

def enrich_owner_schema(spec, schema):
    compiler = spec.compiler_key
    if compiler == 'office_daily':
        _extend_schema_object(schema, {'title': SERVER_TEXT, 'summary': SERVER_TEXT, 'page_identity_validation': _strict_object({'scope': {'type': 'string'}, 'page_title': SERVER_TEXT})})
    return schema
