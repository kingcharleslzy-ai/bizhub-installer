const DEMO_COMPANY_NAME = "示例制造企业样板间";
const DEMO_USERNAME = "bizhub-guest";

function isoAt(daysAgo, hour) {
  const value = new Date();
  value.setUTCHours(hour, 0, 0, 0);
  value.setUTCDate(value.getUTCDate() - daysAgo);
  return value.toISOString();
}

// 演示资料的固定键：往来方、产品、单位的编号由库分配（数字），地点用这里的键做地点编号。
const DEMO_CATALOG = [
  ["party", "demo-supplier-a", "原料供应商甲（演示）", {}],
  ["party", "demo-supplier-b", "包装供应商乙（演示）", {}],
  ["party", "demo-customer-a", "设备客户甲（演示）", {}],
  ["party", "demo-customer-b", "设备客户乙（演示）", {}],
  ["product", "demo-product-component", "标准装配组件（演示）", { product_family: "组件" }],
  ["product", "demo-product-holder", "精密安装座（演示）", { product_family: "组件" }],
  ["product", "demo-product-powder", "通用原料粉（演示）", { product_family: "原料" }],
  ["unit", "demo-unit-piece", "件", { code: "PCS", dimension: "count" }],
  ["unit", "demo-unit-kilogram", "千克", { code: "KG", dimension: "mass" }],
  ["location", "demo-location-main", "样板总仓", { kind: "warehouse" }],
  ["location", "demo-location-production", "生产备料区", { kind: "workshop" }],
];

function demoCatalogDrafts() {
  return DEMO_CATALOG.map(([resource_kind, key, canonical_name, attributes]) => ({
    resource_kind,
    canonical_name,
    location_id: resource_kind === "location" ? key : "",
    source_id: "demo-fixture",
    external_id: key,
    alias: "",
    attributes,
  }));
}

// 把演示键换成库里的编号：catalog 是 /api/delivery/catalog 的读回（按名称找）。
function demoIdResolver(catalog) {
  const groups = { party: "parties", product: "products", unit: "units", location: "locations" };
  const ids = new Map();
  for (const [kind, key, name] of DEMO_CATALOG) {
    const found = (catalog?.[groups[kind]] || []).find((item) => item.canonical_name === name);
    if (found === undefined) throw new Error(`desktop_guest_demo_catalog_missing:${key}`);
    ids.set(key, found.id);
  }
  return (key) => {
    if (!ids.has(key)) throw new Error(`desktop_guest_demo_key_unknown:${key}`);
    return ids.get(key);
  };
}

function demoOwnerCommands(ref = (key) => key) {
  return [
    ["/api/procurement", {
      action: "create",
      idempotency_key: "demo:procurement:create:001",
      order_id: "DEMO-PO-001",
      supplier_party_id: ref("demo-supplier-a"),
      ordered_at: isoAt(4, 2),
      lines: [{
        line_id: "DEMO-PO-001-L1",
        product_id: ref("demo-product-component"),
        unit_id: ref("demo-unit-piece"),
        quantity: "120",
        receive_location_id: "demo-location-main",
      }],
      source_ref: "demo://purchase-contract/001",
      evidence_refs: ["demo://purchase-contract/001"],
    }],
    ["/api/procurement", {
      action: "receive",
      idempotency_key: "demo:procurement:receive:001",
      order_id: "DEMO-PO-001",
      target_line_id: "DEMO-PO-001-L1",
      quantity: "80",
      occurred_at: isoAt(2, 3),
      source_ref: "demo://warehouse-receipt/001",
      evidence_refs: ["demo://warehouse-receipt/001"],
      reason: "游客样板间模拟收货",
    }],
    ["/api/procurement", {
      action: "create",
      idempotency_key: "demo:procurement:create:002",
      order_id: "DEMO-PO-002",
      supplier_party_id: ref("demo-supplier-b"),
      ordered_at: isoAt(1, 2),
      lines: [{
        line_id: "DEMO-PO-002-L1",
        product_id: ref("demo-product-powder"),
        unit_id: ref("demo-unit-kilogram"),
        quantity: "500",
        receive_location_id: "demo-location-production",
      }],
      source_ref: "demo://purchase-contract/002",
      evidence_refs: ["demo://purchase-contract/002"],
    }],
    ["/api/sales", {
      action: "create",
      idempotency_key: "demo:sales:create:001",
      order_id: "DEMO-SO-001",
      customer_party_id: ref("demo-customer-a"),
      ordered_at: isoAt(2, 5),
      lines: [{
        line_id: "DEMO-SO-001-L1",
        product_id: ref("demo-product-component"),
        unit_id: ref("demo-unit-piece"),
        quantity: "50",
        ship_from_location_id: "demo-location-main",
      }],
      source_ref: "demo://sales-contract/001",
      evidence_refs: ["demo://sales-contract/001"],
    }],
    ["/api/sales", {
      action: "fulfill",
      idempotency_key: "demo:sales:fulfill:001",
      order_id: "DEMO-SO-001",
      target_line_id: "DEMO-SO-001-L1",
      quantity: "32",
      occurred_at: isoAt(1, 6),
      source_ref: "demo://shipment/001",
      evidence_refs: ["demo://shipment/001"],
      reason: "游客样板间模拟发货",
    }],
    ["/api/sales", {
      action: "create",
      idempotency_key: "demo:sales:create:002",
      order_id: "DEMO-SO-002",
      customer_party_id: ref("demo-customer-b"),
      ordered_at: isoAt(0, 2),
      lines: [{
        line_id: "DEMO-SO-002-L1",
        product_id: ref("demo-product-holder"),
        unit_id: ref("demo-unit-piece"),
        quantity: "20",
        ship_from_location_id: "demo-location-production",
      }],
      source_ref: "demo://sales-contract/002",
      evidence_refs: ["demo://sales-contract/002"],
    }],
    ["/api/inventory", {
      action: "inbound",
      idempotency_key: "demo:inventory:inbound:001",
      product_id: ref("demo-product-holder"),
      unit_id: ref("demo-unit-piece"),
      quantity: "25",
      from_location_id: null,
      to_location_id: "demo-location-production",
      target_movement_id: null,
      actual_quantity: null,
      occurred_at: isoAt(3, 4),
      source_ref: "demo://opening-balance/001",
      reason: "游客样板间模拟期初库存",
    }],
  ];
}

async function requestJson(fetchRuntime, runtime, pathname, options = {}) {
  const result = await fetchRuntime(runtime, pathname, options);
  if (!result.response.ok) {
    const detail = typeof result.body?.detail === "string"
      ? result.body.detail
      : result.body?.detail?.code || result.body?.detail?.message || result.response.status;
    throw new Error(`desktop_guest_demo_seed_failed:${pathname}:${detail}`);
  }
  return result.body;
}

async function applyOwner(fetchRuntime, runtime, basePath, command) {
  const request = {
    method: "POST",
    headers: {
      "Content-Type": "application/json",
      "X-BizHub-Request": "1",
    },
  };
  const preview = await requestJson(fetchRuntime, runtime, `${basePath}/preview`, {
    ...request,
    body: JSON.stringify(command),
  });
  return requestJson(fetchRuntime, runtime, `${basePath}/apply`, {
    ...request,
    body: JSON.stringify(preview),
  });
}

async function seedGuestDemo(runtime, fetchRuntime) {
  const onboarding = await requestJson(
    fetchRuntime,
    runtime,
    "/api/workspace-onboarding/state",
  );
  await requestJson(
    fetchRuntime,
    runtime,
    "/api/workspace-onboarding/enter",
    {
      method: "POST",
      headers: { "Content-Type": "application/json", "X-BizHub-Request": "1" },
      body: JSON.stringify({
        schema_version: "bizhub.workspace-onboarding-state.v1",
        expected_revision: onboarding.revision,
        idempotency_key: "guest-demo-enter-v1",
      }),
    },
  );
  const catalogPreview = await requestJson(
    fetchRuntime,
    runtime,
    "/api/master-data/catalog/preview",
    {
      method: "POST",
      headers: { "Content-Type": "application/json", "X-BizHub-Request": "1" },
      body: JSON.stringify({ drafts: demoCatalogDrafts() }),
    },
  );
  const catalog = await requestJson(
    fetchRuntime,
    runtime,
    "/api/master-data/catalog/apply",
    {
      method: "POST",
      headers: { "Content-Type": "application/json", "X-BizHub-Request": "1" },
      body: JSON.stringify(catalogPreview),
    },
  );
  const ref = demoIdResolver(await requestJson(fetchRuntime, runtime, "/api/delivery/catalog"));
  const owners = [];
  for (const [basePath, command] of demoOwnerCommands(ref)) {
    owners.push(await applyOwner(fetchRuntime, runtime, basePath, command));
  }
  const [overview, inventory] = await Promise.all([
    requestJson(fetchRuntime, runtime, "/api/delivery/overview"),
    requestJson(fetchRuntime, runtime, "/api/delivery/inventory"),
  ]);
  if (
    overview.parties !== 4
    || overview.products !== 3
    || overview.procurement_orders !== 2
    || overview.sales_orders !== 2
    || overview.inventory_movements !== 3
    || inventory.balances?.length !== 2
  ) {
    throw new Error("desktop_guest_demo_readback_invalid");
  }
  return {
    schema_version: "bizhub.desktop-guest-demo-readback.v1",
    catalog_owner: catalog.owner_ref,
    owner_refs: owners.map((item) => item.owner_ref),
    overview,
    inventory_balances: inventory.balances,
  };
}

module.exports = {
  DEMO_COMPANY_NAME,
  DEMO_USERNAME,
  demoCatalogDrafts,
  demoIdResolver,
  demoOwnerCommands,
  seedGuestDemo,
};
