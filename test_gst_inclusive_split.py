import os
import sys
from decimal import Decimal

sys.path.append(os.path.join(os.path.dirname(__file__), "backend"))
os.environ.setdefault("DJANGO_SETTINGS_MODULE", "billing_backend.settings")
import django
django.setup()

from django.test import Client
from django.contrib.auth.models import User
from billing.models import Product, Customer, Invoice, InvoiceItem
from billing.pdf_generator import generate_invoice_pdf

def test_gst_inclusive_and_splits():
    print("[*] Starting GST 18% Inclusive & 9%+9% Split Verification...")
    client = Client()

    # Login as admin
    login_resp = client.post("/login/", {"username": "admin", "password": "admin123"})
    assert login_resp.status_code == 302, f"Login failed: {login_resp.status_code}"
    sec = client.session.get("sec_token", "")

    # Clean up any previous test product
    Product.objects.filter(sku="GST-118-TEST").delete()

    # 1. Product Add: Test adding product with Selling Price = 118.00 and 18% GST
    print("\n[1] Testing Product Add with 18% GST...")
    add_resp = client.post(f"/products/add/?sec={sec}", {
        "name": "GST Test Item 1",
        "name_tamil": "ஜிஎஸ்டி பொருள் 1",
        "sku": "GST-118-TEST",
        "category": "General",
        "unit": "PCS",
        "price": "118.00",
        "cost_price": "80.00",
        "tax_percent": "18.00",
        "hsn_code": "8471",
        "stock_quantity": "50.00"
    }, HTTP_X_REQUESTED_WITH="XMLHttpRequest")
    assert add_resp.status_code == 200, f"Product add failed: {add_resp.content}"
    prod = Product.objects.get(sku="GST-118-TEST")
    assert prod.price == Decimal("118.00")
    assert prod.tax_percent == Decimal("18.00")
    print(f"    [+] Product added successfully: SKU={prod.sku}, Price={prod.price}, Tax={prod.tax_percent}% [OK]")

    # 2. Product Edit: Alter amount and test
    print("\n[2] Testing Product Alter / Edit with updated amount...")
    edit_resp = client.post(f"/products/{prod.id}/edit/?sec={sec}", {
        "name": "GST Test Item 1 Altered",
        "name_tamil": "ஜிஎஸ்டி பொருள் 1 திருத்தப்பட்டது",
        "category": "General",
        "unit": "PCS",
        "price": "236.00",
        "cost_price": "160.00",
        "tax_percent": "18.00",
        "hsn_code": "8471",
        "stock_quantity": "100.00"
    }, HTTP_X_REQUESTED_WITH="XMLHttpRequest")
    assert edit_resp.status_code == 200, f"Product edit failed: {edit_resp.content}"
    prod.refresh_from_db()
    assert prod.price == Decimal("236.00")
    assert prod.stock_quantity == Decimal("100.00")
    print(f"    [+] Product edited successfully: Price={prod.price}, Stock={prod.stock_quantity} [OK]")

    # 3. Create Bill with 18% GST Inclusive Selling Price
    # Selling Price = 236.00, Qty = 2 => Total Gross = 472.00
    # Taxable Base = (472 * 100) / 118 = 400.00
    # Total Tax (18%) = 72.00
    # CGST (9%) = 36.00
    # SGST (9%) = 36.00
    print("\n[3] Testing Bill Creation (billing_page) with 18% GST Inclusive Price...")
    customer = Customer.objects.filter(phone="9998887776").first()
    if not customer:
        customer = Customer.objects.create(phone="9998887776", name="GST Customer")
    bill_data = {
        "customer_phone": "9998887776",
        "customer_name": "GST Customer",
        "payment_method": "Cash",
        "paid_amount": "472.00",
        "grand_total": "472.00",
        "discount_amount": "0.00",
        "product_id[]": [str(prod.id)],
        "product_name[]": [prod.name],
        "sku[]": [prod.sku],
        "unit[]": ["PCS"],
        "unit_price[]": ["236.00"],
        "quantity[]": ["2"],
        "tax_percent[]": ["18.00"],
        "hsn[]": ["8471"],
        "notes": "GST 18% split test bill",
    }
    bill_resp = client.post(f"/billing/?sec={sec}", bill_data, follow=True)
    assert bill_resp.status_code == 200

    invoice = Invoice.objects.filter(notes="GST 18% split test bill").latest("id")
    print(f"    [+] Bill created: Invoice #{invoice.invoice_number}")
    print(f"        Grand Total: Rs. {invoice.grand_total}")
    print(f"        Taxable Subtotal: Rs. {invoice.taxable_subtotal}")
    print(f"        Total Tax (18%): Rs. {invoice.tax_amount}")
    print(f"        CGST Total (9%): Rs. {invoice.cgst_total}")
    print(f"        SGST Total (9%): Rs. {invoice.sgst_total}")

    assert invoice.grand_total == Decimal("472.00"), f"Expected 472.00, got {invoice.grand_total}"
    assert invoice.taxable_subtotal == Decimal("400.00"), f"Expected 400.00, got {invoice.taxable_subtotal}"
    assert invoice.tax_amount == Decimal("72.00"), f"Expected 72.00, got {invoice.tax_amount}"
    assert invoice.cgst_total == Decimal("36.00"), f"Expected 36.00, got {invoice.cgst_total}"
    assert invoice.sgst_total == Decimal("36.00"), f"Expected 36.00, got {invoice.sgst_total}"

    item = invoice.items.first()
    assert item is not None
    print(f"    [+] Line Item Check: Qty={item.quantity}, Price={item.unit_price}, TaxableRate={item.taxable_rate}")
    print(f"        Item CGST ({item.cgst_rate}%): Rs. {item.cgst_amount}")
    print(f"        Item SGST ({item.sgst_rate}%): Rs. {item.sgst_amount}")
    assert item.cgst_rate == Decimal("9.00")
    assert item.sgst_rate == Decimal("9.00")
    assert item.cgst_amount == Decimal("36.00")
    assert item.sgst_amount == Decimal("36.00")
    assert item.taxable_amount == Decimal("400.00")

    # 4. Test Invoice Detail HTML View for CGST (9%) and SGST (9%) display
    print("\n[4] Testing Invoice Detail HTML Rendering...")
    detail_resp = client.get(f"/invoices/{invoice.id}/?sec={sec}")
    assert detail_resp.status_code == 200
    detail_html = detail_resp.content.decode("utf-8")
    assert "CGST" in detail_html, "CGST missing in invoice detail"
    assert "SGST" in detail_html, "SGST missing in invoice detail"
    assert "9.0" in detail_html or "9%" in detail_html or "36.00" in detail_html
    print("    [+] Invoice Detail displays CGST and SGST split rows [OK]")

    # 5. Test Invoice Alteration / Edit
    print("\n[5] Testing Invoice Alter / Edit (invoice_edit)...")
    # Change quantity from 2 to 1 (Grand Total becomes 236.00, Taxable = 200.00, CGST = 18.00, SGST = 18.00)
    edit_inv_data = {
        "customer_phone": "9998887776",
        "customer_name": "GST Customer",
        "payment_method": "Cash",
        "paid_amount": "236.00",
        "grand_total": "236.00",
        "discount_amount": "0.00",
        "product_id[]": [str(prod.id)],
        "unit[]": ["PCS"],
        "unit_price[]": ["236.00"],
        "quantity[]": ["1"],
        "notes": "Altered invoice to 1 quantity",
    }
    edit_inv_resp = client.post(f"/invoices/{invoice.id}/edit/?sec={sec}", edit_inv_data, follow=True)
    assert edit_inv_resp.status_code == 200
    invoice.refresh_from_db()
    print(f"    [+] Altered Bill: Grand Total = Rs. {invoice.grand_total}")
    print(f"        Taxable Subtotal: Rs. {invoice.taxable_subtotal}")
    print(f"        Total Tax (18%): Rs. {invoice.tax_amount}")
    print(f"        CGST (9%): Rs. {invoice.cgst_total}, SGST (9%): Rs. {invoice.sgst_total}")
    assert invoice.grand_total == Decimal("236.00")
    assert invoice.taxable_subtotal == Decimal("200.00")
    assert invoice.tax_amount == Decimal("36.00")
    assert invoice.cgst_total == Decimal("18.00")
    assert invoice.sgst_total == Decimal("18.00")

    # 6. Test PDF Generation
    print("\n[6] Testing Invoice PDF generation with 9%+9% GST split...")
    pdf_bytes = generate_invoice_pdf(invoice)
    assert len(pdf_bytes) > 500, "PDF generation failed or returned empty bytes"
    print(f"    [+] PDF generated successfully ({len(pdf_bytes)} bytes) [OK]")

    # Cleanup test data
    invoice.delete()
    prod.delete()
    print("\n[✓] ALL GST 18% INCLUSIVE & 9%+9% SPLIT TESTS PASSED SUCCESSFULLY!")

if __name__ == "__main__":
    test_gst_inclusive_and_splits()
