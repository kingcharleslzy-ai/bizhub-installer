import frappe


def attachments(doctype, name):
    """List the same visible attachments as the document's original-file viewer."""
    if not name:
        return []
    try:
        return frappe.get_list("File", filters={"attached_to_doctype": doctype, "attached_to_name": name},
                               fields=["name", "file_name", "file_url", "file_size"],
                               order_by="creation asc", page_length=50)
    except frappe.PermissionError:
        return []
