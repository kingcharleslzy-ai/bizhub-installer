// 按总数对账：每家客户、每个货品的剩余未开票（期初＋出货−退回−已开票）和应收余额，算法在同目录的 .py。
frappe.query_reports["Customer Totals Reconciliation"] = {
	filters: [
		{
			fieldname: "company",
			label: __("Company"),
			fieldtype: "Link",
			options: "Company",
			default: frappe.defaults.get_user_default("Company"),
			reqd: 1,
		},
		{
			fieldname: "customer",
			label: __("Customer"),
			fieldtype: "Link",
			options: "Customer",
		},
		{
			fieldname: "as_of_date",
			label: __("截至日"),
			fieldtype: "Date",
		},
	],
	tree: true,
	name_field: "customer",
	initial_depth: 1,
};
