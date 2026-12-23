import uuid
from decimal import Decimal
from datetime import timedelta
from django.db import models
from django.utils import timezone
from django.contrib.auth.models import User


CATEGORY_HSN_MAP = {
    'groceries': '1006',
    'grocery': '1006',
    'rice': '1006',
    'grain': '1006',
    'wheat': '1001',
    'pulse': '0713',
    'dal': '0713',
    'dhal': '0713',
    'oil': '1515',
    'sugar': '1701',
    'spice': '0910',
    'masala': '0910',
    'tea': '0902',
    'coffee': '0901',
    'beverage': '2202',
    'drink': '2202',
    'dairy': '0405',
    'milk': '0401',
    'ghee': '0405',
    'snack': '1905',
    'biscuit': '1905',
    'bakery': '1905',
    'stationery': '4820',
    'paper': '4820',
    'book': '4901',
    'electronic': '8471',
    'mouse': '8471',
    'keyboard': '8471',
    'computer': '8471',
    'accessories': '8473',
    'household': '3402',
    'cleaning': '3402',
    'detergent': '3402',
    'soap': '3401',
    'personal care': '3305',
    'textile': '6203',
    'clothing': '6203',
    'garment': '6203',
    'hardware': '8205',
    'medicine': '3004',
    'pharmacy': '3004',
    'provisions': '2106',
    'general': '2106',
}

def get_default_hsn_code(category_name="", product_name=""):
    c = (category_name or "").lower().strip()
    for key, hsn in CATEGORY_HSN_MAP.items():
        if key in c:
            return hsn
    p = (product_name or "").lower().strip()
    for key, hsn in CATEGORY_HSN_MAP.items():
        if key in p:
            return hsn
    return "2106"


class Product(models.Model):
    UNIT_CHOICES = (
        ("KG", "Kilogram (KG)"),
        ("Gram", "Gram (g)"),
        ("Pack", "Pack / Bag (Pack)"),
        ("Box", "Box"),
        ("Pcs", "Pieces (Pcs)"),
        ("Ltr", "Liter (Ltr)"),
        ("Set", "Set"),
        ("Nos", "Numbers (Nos)"),
        ("Unit", "Unit"),
    )

    name_tamil = models.CharField(max_length=200, default="", blank=True, help_text="Tamil Name (e.g. அரிசி, சர்க்கரை)")
    name = models.CharField(max_length=200, blank=True, default="", help_text="English Name (Optional)")
    client = models.ForeignKey(User, on_delete=models.CASCADE, null=True, blank=True, related_name="products")
    sku = models.CharField(max_length=50, db_index=True)
    category = models.CharField(max_length=100, default="General", db_index=True)
    price = models.DecimalField(max_digits=12, decimal_places=2, help_text="Selling price")
    cost_price = models.DecimalField(max_digits=12, decimal_places=2, default=0.00, help_text="Purchase / Buy price")
    tax_percent = models.DecimalField(max_digits=5, decimal_places=2, default=0.00, help_text="GST / Tax percentage")
    hsn_code = models.CharField(max_length=50, blank=True, default="", help_text="HSN / SAC Code")
    supplier = models.ForeignKey("Supplier", on_delete=models.SET_NULL, null=True, blank=True, related_name="products")
    supplier_name = models.CharField(max_length=200, blank=True, default="")
    supplier_gst = models.CharField(max_length=50, blank=True, default="")
    stock_quantity = models.DecimalField(max_digits=10, decimal_places=2, default=0.00)
    unit = models.CharField(max_length=20, choices=UNIT_CHOICES, default="KG")
    is_active = models.BooleanField(default=True)
    is_deleted = models.BooleanField(default=False, db_index=True)
    deleted_at = models.DateTimeField(null=True, blank=True, db_index=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["name_tamil", "name"]
        unique_together = [("client", "sku")]

    @property
    def display_name(self):
        if self.name_tamil and self.name:
            return f"{self.name_tamil} / {self.name}"
        return self.name_tamil or self.name

    def save(self, *args, **kwargs):
        if not self.hsn_code:
            self.hsn_code = get_default_hsn_code(self.category, self.name or self.name_tamil)
        super().save(*args, **kwargs)

    def __str__(self):
        return f"{self.display_name} ({self.unit}) - ₹{self.price}"


class ProductCategory(models.Model):
    """Product Categories created by shop admin / client"""
    name = models.CharField(max_length=100)
    client = models.ForeignKey(User, on_delete=models.CASCADE, null=True, blank=True, related_name="product_categories")
    is_deleted = models.BooleanField(default=False, db_index=True)
    deleted_at = models.DateTimeField(null=True, blank=True, db_index=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["name"]

    def __str__(self):
        return self.name


class Customer(models.Model):
    name = models.CharField(max_length=150)
    client = models.ForeignKey(User, on_delete=models.CASCADE, null=True, blank=True, related_name="customers")
    phone = models.CharField(max_length=20, blank=True, null=True, db_index=True)
    email = models.EmailField(blank=True, null=True)
    address = models.TextField(blank=True, null=True)
    gst_number = models.CharField(max_length=30, blank=True, null=True)
    state_name = models.CharField(max_length=100, default="Tamil Nadu", blank=True, help_text="State Name")
    state_code = models.CharField(max_length=10, default="33", blank=True, help_text="State Code")
    notes = models.TextField(blank=True, default="")
    is_deleted = models.BooleanField(default=False, db_index=True)
    deleted_at = models.DateTimeField(null=True, blank=True, db_index=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["-created_at"]

    def __str__(self):
        return f"{self.name} {f'({self.phone})' if self.phone else ''}"

    @property
    def total_billed(self):
        return self.invoices.filter(is_deleted=False).aggregate(total=models.Sum("grand_total"))["total"] or Decimal("0.00")

    @property
    def total_paid(self):
        return self.invoices.filter(is_deleted=False).aggregate(total=models.Sum("paid_amount"))["total"] or Decimal("0.00")

    @property
    def total_pending(self):
        return self.invoices.filter(is_deleted=False).aggregate(total=models.Sum("balance_amount"))["total"] or Decimal("0.00")


class Branch(models.Model):
    """
    Shop Branches Management:
    Allows admin to add and manage shop branches before generating Express Bills.
    """
    name = models.CharField(max_length=150, help_text="Branch / Shop Name (e.g. Main Shop, Branch 1)")
    branch_code = models.CharField(max_length=50, unique=True, help_text="Branch Identifier Code (e.g. BR-01)")
    client = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True, related_name="branches")
    phone = models.CharField(max_length=20, blank=True, default="")
    email = models.EmailField(blank=True, default="")
    address = models.TextField(blank=True, default="")
    manager_name = models.CharField(max_length=150, blank=True, default="")
    is_active = models.BooleanField(default=True)
    is_default = models.BooleanField(default=False)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["name"]

    def __str__(self):
        return f"{self.name} ({self.branch_code})"

    @classmethod
    def get_default_branch(cls, user=None):
        b = None
        if user is not None:
            b = cls.objects.filter(is_default=True, client=user, is_active=True).first()
            if not b:
                b = cls.objects.filter(is_default=True, client=user).first()
        if not b:
            b = cls.objects.filter(is_default=True, client__isnull=True, is_active=True).first()
        if not b:
            b = cls.objects.filter(is_default=True).first()
        if not b:
            b = cls.objects.filter(is_active=True).first()
        if not b:
            b, _ = cls.objects.get_or_create(
                branch_code="MAIN-01",
                defaults={
                    "name": "Main Shop Branch",
                    "address": "Main Commercial Complex",
                    "phone": "+91 98765 43210",
                    "is_default": True,
                    "is_active": True,
                }
            )
        return b


class Supplier(models.Model):
    """Buyer / Supplier details for Stock Purchases and Inward entries"""
    client = models.ForeignKey(User, on_delete=models.CASCADE, null=True, blank=True, related_name="suppliers")
    company_name = models.CharField(max_length=200, db_index=True, help_text="Company Name")
    contact_person = models.CharField(max_length=150, blank=True, default="", help_text="Contact Person Name")
    gstin = models.CharField(max_length=50, blank=True, default="", db_index=True, help_text="GSTIN Number")
    mobile = models.CharField(max_length=20, blank=True, default="", db_index=True, help_text="Mobile Number")
    email = models.CharField(max_length=150, blank=True, default="", help_text="Email Address")
    billing_address = models.TextField(blank=True, default="", help_text="Billing Address")
    state = models.CharField(max_length=100, default="Tamil Nadu", blank=True, help_text="State")
    state_code = models.CharField(max_length=10, default="33", blank=True, help_text="State Code")
    is_deleted = models.BooleanField(default=False, db_index=True)
    deleted_at = models.DateTimeField(null=True, blank=True, db_index=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["company_name"]

    def __str__(self):
        return f"{self.company_name} ({self.mobile or self.gstin or 'No Contact'})"


class Purchase(models.Model):
    """Tracks store purchases / supplier bills & payables"""
    PAYMENT_METHODS = (
        ("Cash", "Cash"),
        ("Online", "Online Payment (UPI/Card)"),
        ("Bank Transfer", "Bank Transfer"),
        ("Credit", "Credit / Due"),
    )

    PAYMENT_STATUS = (
        ("Paid", "Paid"),
        ("Partial", "Partial"),
        ("Pending", "Pending / Due"),
    )

    purchase_uuid = models.UUIDField(default=uuid.uuid4, unique=True, db_index=True)
    purchase_number = models.CharField(max_length=50, unique=True, db_index=True)
    client = models.ForeignKey(User, on_delete=models.CASCADE, null=True, blank=True, related_name="purchases")
    supplier = models.ForeignKey(Supplier, on_delete=models.SET_NULL, null=True, blank=True, related_name="purchases")
    supplier_name = models.CharField(max_length=200, default="Vendor")
    supplier_company_name = models.CharField(max_length=200, blank=True, default="")
    contact_person = models.CharField(max_length=150, blank=True, default="")
    gstin = models.CharField(max_length=50, blank=True, default="")
    mobile = models.CharField(max_length=20, blank=True, default="")
    email = models.CharField(max_length=150, blank=True, default="")
    billing_address = models.TextField(blank=True, default="")
    state = models.CharField(max_length=100, default="Tamil Nadu", blank=True)
    state_code = models.CharField(max_length=10, default="33", blank=True)
    invoice_number = models.CharField(max_length=100, blank=True, default="", help_text="Supplier Invoice Number")
    purchase_date = models.DateField(default=timezone.now, help_text="Purchase Date")
    subtotal = models.DecimalField(max_digits=12, decimal_places=2, default=Decimal("0.00"))
    tax_amount = models.DecimalField(max_digits=12, decimal_places=2, default=Decimal("0.00"))
    discount_amount = models.DecimalField(max_digits=12, decimal_places=2, default=Decimal("0.00"))
    total_amount = models.DecimalField(max_digits=12, decimal_places=2, default=Decimal("0.00"))
    paid_amount = models.DecimalField(max_digits=12, decimal_places=2, default=Decimal("0.00"))
    balance_amount = models.DecimalField(max_digits=12, decimal_places=2, default=Decimal("0.00"))
    payment_method = models.CharField(max_length=30, choices=PAYMENT_METHODS, default="Cash")
    payment_status = models.CharField(max_length=20, choices=PAYMENT_STATUS, default="Paid")
    notes = models.TextField(blank=True, default="")
    is_deleted = models.BooleanField(default=False, db_index=True)
    deleted_at = models.DateTimeField(null=True, blank=True, db_index=True)
    created_at = models.DateTimeField(default=timezone.now)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["-created_at"]

    @classmethod
    def generate_purchase_number(cls, user=None):
        import re
        fy = Invoice.get_indian_financial_year()
        pattern_prefix = f"PO/{fy}/"
        existing = cls.objects.filter(purchase_number__startswith=pattern_prefix).values_list("purchase_number", flat=True)
        max_seq = 0
        seq_regex = re.compile(rf"^{re.escape(pattern_prefix)}(\d+)")
        for num in existing:
            m = seq_regex.match(str(num).strip())
            if m:
                try:
                    val = int(m.group(1))
                    if val > max_seq:
                        max_seq = val
                except (ValueError, TypeError):
                    pass
        next_seq = max_seq + 1
        cand = f"{pattern_prefix}{next_seq:03d}"
        while cls.objects.filter(purchase_number=cand).exists():
            next_seq += 1
            cand = f"{pattern_prefix}{next_seq:03d}"
        return cand

    def save(self, *args, **kwargs):
        if not self.purchase_number:
            self.purchase_number = self.__class__.generate_purchase_number(user=self.client)
        self.subtotal = Decimal(str(self.subtotal or "0.00"))
        self.tax_amount = Decimal(str(self.tax_amount or "0.00"))
        self.discount_amount = Decimal(str(self.discount_amount or "0.00"))
        self.total_amount = Decimal(str(self.total_amount or "0.00"))
        self.paid_amount = Decimal(str(self.paid_amount or "0.00"))

        if self.total_amount == Decimal("0.00") and (self.subtotal > Decimal("0.00") or self.tax_amount > Decimal("0.00")):
            self.total_amount = max(Decimal("0.00"), self.subtotal + self.tax_amount - self.discount_amount)
        elif self.subtotal == Decimal("0.00") and self.total_amount > Decimal("0.00"):
            self.subtotal = self.total_amount

        if self._state.adding and self.paid_amount == Decimal("0.00") and self.payment_status == "Paid" and self.total_amount > Decimal("0.00"):
            self.paid_amount = self.total_amount

        self.balance_amount = max(Decimal("0.00"), self.total_amount - self.paid_amount)
        if self.total_amount > Decimal("0.00") and self.balance_amount == Decimal("0.00") and self.paid_amount >= self.total_amount:
            self.payment_status = "Paid"
        elif self.paid_amount > Decimal("0.00") and self.balance_amount > Decimal("0.00"):
            self.payment_status = "Partial"
        elif self.total_amount == Decimal("0.00") and self.payment_status == "Paid":
            self.payment_status = "Paid"
        else:
            self.payment_status = "Pending"
        super().save(*args, **kwargs)

    def __str__(self):
        return f"Purchase #{self.purchase_number} - {self.supplier_company_name or self.supplier_name} - ₹{self.total_amount}"


class PurchaseItem(models.Model):
    """Line items inside a supplier Purchase Bill"""
    purchase = models.ForeignKey(Purchase, on_delete=models.CASCADE, related_name="items")
    product = models.ForeignKey(Product, on_delete=models.SET_NULL, null=True, blank=True, related_name="purchase_items")
    item_name = models.CharField(max_length=200)
    item_sku = models.CharField(max_length=50, blank=True, default="")
    unit = models.CharField(max_length=20, default="KG")
    unit_price = models.DecimalField(max_digits=12, decimal_places=2, default=Decimal("0.00"))
    quantity = models.DecimalField(max_digits=10, decimal_places=2, default=Decimal("1.00"))
    tax_percent = models.DecimalField(max_digits=5, decimal_places=2, default=Decimal("0.00"))
    tax_amount = models.DecimalField(max_digits=12, decimal_places=2, default=Decimal("0.00"))
    total_price = models.DecimalField(max_digits=12, decimal_places=2, default=Decimal("0.00"))

    def __str__(self):
        return f"{self.item_name} ({self.quantity} {self.unit}) = ₹{self.total_price}"


def amount_to_words_inr(amount, currency_name="INR"):
    """
    Converts a numeric amount into Indian currency in words (letters).
    Example: 1250.50 -> "Rupees One Thousand Two Hundred Fifty and Fifty Paise Only"
             500 -> "Rupees Five Hundred Only"
             0 -> "Rupees Zero Only"
    """
    try:
        amount = float(amount or 0)
    except (TypeError, ValueError):
        return ""

    if amount < 0:
        return "Minus " + amount_to_words_inr(-amount)

    ones = {
        0: "Zero", 1: "One", 2: "Two", 3: "Three", 4: "Four", 5: "Five",
        6: "Six", 7: "Seven", 8: "Eight", 9: "Nine", 10: "Ten",
        11: "Eleven", 12: "Twelve", 13: "Thirteen", 14: "Fourteen", 15: "Fifteen",
        16: "Sixteen", 17: "Seventeen", 18: "Eighteen", 19: "Nineteen"
    }
    tens = {
        2: "Twenty", 3: "Thirty", 4: "Forty", 5: "Fifty",
        6: "Sixty", 7: "Seventy", 8: "Eighty", 9: "Ninety"
    }

    def two_digits(n):
        if n < 20:
            return ones.get(n, "")
        div, rem = divmod(n, 10)
        return tens.get(div, "") + ((" " + ones.get(rem, "")) if rem else "")

    def three_digits(n):
        if n >= 100:
            div, rem = divmod(n, 100)
            return ones.get(div, "") + " Hundred" + ((" " + two_digits(rem)) if rem else "")
        return two_digits(n)

    rupees = int(amount)
    paise = int(round((amount - rupees) * 100))

    if rupees == 0 and paise == 0:
        return f"{currency_name} Zero Only" if currency_name else "Zero Only"

    parts = []
    crores, rem = divmod(rupees, 10000000)
    lakhs, rem = divmod(rem, 100000)
    thousands, rem = divmod(rem, 1000)
    hundreds = rem

    if crores:
        if crores >= 100:
            parts.append(three_digits(crores) + " Crore")
        else:
            parts.append(two_digits(crores) + " Crore")
    if lakhs:
        parts.append(two_digits(lakhs) + " Lakh")
    if thousands:
        parts.append(two_digits(thousands) + " Thousand")
    if hundreds:
        parts.append(three_digits(hundreds))

    rupees_str = " ".join(parts).strip() if parts else "Zero"
    prefix = f"{currency_name} " if currency_name else ""
    res = f"{prefix}{rupees_str}"
    if paise > 0:
        res += f" and {two_digits(paise)} Paise"
    res += " Only"
    return res


class Invoice(models.Model):
    PAYMENT_METHODS = (
        ("Cash", "Cash"),
        ("Online", "Online Payment (UPI/Card)"),
        ("Bank Transfer", "Bank Transfer"),
        ("Credit", "Credit / Due"),
    )

    PAYMENT_STATUS = (
        ("Paid", "Paid"),
        ("Pending", "Pending / Due"),
        ("Partial", "Partial"),
    )

    SOURCE_CHOICES = (
        ("windows_app", "Windows Desktop App"),
        ("web_mobile", "Web / Mobile"),
    )

    invoice_uuid = models.UUIDField(default=uuid.uuid4, unique=True, db_index=True)
    invoice_number = models.CharField(max_length=50, unique=True, db_index=True)
    client = models.ForeignKey(User, on_delete=models.CASCADE, null=True, blank=True, related_name="invoices")
    branch = models.ForeignKey(Branch, on_delete=models.SET_NULL, null=True, blank=True, related_name="invoices")
    branch_name = models.CharField(max_length=150, blank=True, default="Main Shop Branch")
    customer = models.ForeignKey(Customer, on_delete=models.SET_NULL, null=True, blank=True, related_name="invoices")
    customer_name = models.CharField(max_length=150, default="Cash Customer")
    customer_phone = models.CharField(max_length=20, blank=True, default="")
    customer_address = models.TextField(blank=True, default="")
    subtotal = models.DecimalField(max_digits=12, decimal_places=2, default=0.00)
    tax_amount = models.DecimalField(max_digits=12, decimal_places=2, default=0.00)
    discount_amount = models.DecimalField(max_digits=12, decimal_places=2, default=0.00)
    grand_total = models.DecimalField(max_digits=12, decimal_places=2, default=0.00)
    
    # Customer Paid & Balance tracking
    paid_amount = models.DecimalField(max_digits=12, decimal_places=2, default=0.00, help_text="Amount customer paid")
    balance_amount = models.DecimalField(max_digits=12, decimal_places=2, default=0.00, help_text="Remaining balance due")

    payment_method = models.CharField(max_length=30, choices=PAYMENT_METHODS, default="Cash")
    payment_status = models.CharField(max_length=20, choices=PAYMENT_STATUS, default="Paid")
    source = models.CharField(max_length=30, choices=SOURCE_CHOICES, default="windows_app")
    notes = models.TextField(blank=True, default="")
    order_number = models.CharField(max_length=100, blank=True, default="", help_text="Buyer's Order No.")
    order_date = models.DateField(null=True, blank=True, help_text="Buyer's Order Date")
    dispatch_doc_no = models.CharField(max_length=100, blank=True, default="", help_text="Dispatch Doc No.")
    delivery_note_date = models.DateField(null=True, blank=True, help_text="Delivery Note Date")
    dispatched_through = models.CharField(max_length=100, blank=True, default="", help_text="Dispatched through")
    destination = models.CharField(max_length=100, blank=True, default="", help_text="Destination")
    terms_of_delivery = models.TextField(blank=True, default="", help_text="Terms of Delivery")
    seller_state_name = models.CharField(max_length=100, default="Tamil Nadu", blank=True, help_text="Seller State Name")
    seller_state_code = models.CharField(max_length=10, default="33", blank=True, help_text="Seller State Code")
    customer_state_name = models.CharField(max_length=100, default="Tamil Nadu", blank=True, help_text="Customer State Name")
    customer_state_code = models.CharField(max_length=10, default="33", blank=True, help_text="Customer State Code")
    customer_gstin = models.CharField(max_length=50, blank=True, default="", help_text="Customer GSTIN/UIN")
    is_gst_bill = models.BooleanField(default=True, help_text="True if GST Bill (18% CGST+SGST), False if Non-GST Bill")
    taxable_subtotal = models.DecimalField(max_digits=12, decimal_places=2, default=Decimal("0.00"), help_text="Total Taxable Value")
    cgst_total = models.DecimalField(max_digits=12, decimal_places=2, default=Decimal("0.00"), help_text="CGST Total")
    sgst_total = models.DecimalField(max_digits=12, decimal_places=2, default=Decimal("0.00"), help_text="SGST Total")
    igst_total = models.DecimalField(max_digits=12, decimal_places=2, default=Decimal("0.00"), help_text="IGST Total")
    round_off = models.DecimalField(max_digits=8, decimal_places=2, default=Decimal("0.00"), help_text="Round Off (+ or -)")
    is_empty = models.BooleanField(default=False, db_index=True, help_text="True when bill was emptied/voided while retaining invoice number for future reuse")
    is_deleted = models.BooleanField(default=False, db_index=True)
    deleted_at = models.DateTimeField(null=True, blank=True, db_index=True)
    created_at = models.DateTimeField(default=timezone.now)
    synced_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["-created_at"]

    @classmethod
    def get_indian_financial_year(cls, dt=None):
        """
        Determines the Indian financial year string (April to March).
        Example: April 2026 to March 2027 -> '26/27'
                 April 2027 to March 2028 -> '27/28'
        """
        if dt is None:
            dt = timezone.localtime()
        year = dt.year
        month = dt.month
        if month >= 4:
            start_yy = year % 100
            end_yy = (year + 1) % 100
        else:
            start_yy = (year - 1) % 100
            end_yy = year % 100
        return f"{start_yy:02d}/{end_yy:02d}"

    @classmethod
    def get_financial_year_prefix(cls, target_date=None):
        """
        Calculates 8-digit Indian Financial Year Prefix (YYYYYYYY):
        FY starts 1 April and ends 31 March.
        Examples:
          31 March 2026 -> '20252026'
          1 April 2026  -> '20262027'
          31 March 2027 -> '20262027'
          1 April 2027  -> '20272028'
          1 April 2028  -> '20282029'
        """
        from datetime import datetime, date
        if target_date is None:
            target_date = timezone.now().date()
        elif isinstance(target_date, datetime):
            target_date = target_date.date()
        elif isinstance(target_date, str):
            try:
                target_date = datetime.strptime(str(target_date)[:10], "%Y-%m-%d").date()
            except Exception:
                target_date = timezone.now().date()

        if target_date.month >= 4:
            start_year = target_date.year
            end_year = target_date.year + 1
        else:
            start_year = target_date.year - 1
            end_year = target_date.year

        return f"{start_year}{end_year}"

    @classmethod
    def get_max_sequence(cls, series_prefix):
        import re
        seq_regex = re.compile(rf"^{re.escape(series_prefix)}(\d+)$")
        max_seq = 0

        active_numbers = cls.objects.filter(
            invoice_number__startswith=series_prefix
        ).values_list("invoice_number", flat=True)
        for num in active_numbers:
            m = seq_regex.match(str(num).strip())
            if m:
                try:
                    val = int(m.group(1))
                    if val > max_seq:
                        max_seq = val
                except (ValueError, TypeError):
                    pass

        try:
            deleted_numbers = DeletedInvoice.objects.filter(
                invoice_number__startswith=series_prefix
            ).values_list("invoice_number", flat=True)
            for num in deleted_numbers:
                m = seq_regex.match(str(num).strip())
                if m:
                    try:
                        val = int(m.group(1))
                        if val > max_seq:
                            max_seq = val
                    except (ValueError, TypeError):
                        pass
        except Exception:
            pass
        return max_seq

    @classmethod
    def generate_invoice_number(cls, prefix=None, user=None, date_str=None, is_gst_bill=True, min_seq=0):
        """
        Generates automatic continuous sequential invoice number:
          - With GST (is_gst_bill=True): YYYYYYYYNNN (e.g., 20262027001)
          - Without GST (is_gst_bill=False): NG-YYYYYYYYNNN (e.g., NG-20262027001)
        Rules:
          - Always continues the active sequence seamlessly even if a particular/past bill date is chosen
          - Separate sequential counters for GST vs Without-GST bills
          - Coordinates with Cloud min_seq so Web and Windows EXE share one continuous sequence
          - Never duplicates invoice numbers or reuses deleted numbers
        """
        fy_prefix = cls.get_financial_year_prefix(None)
        series_prefix = fy_prefix if is_gst_bill else f"NG-{fy_prefix}"
        max_seq = max(cls.get_max_sequence(series_prefix), int(min_seq or 0))
        next_seq = max_seq + 1
        new_inv_num = f"{series_prefix}{next_seq:03d}"

        while (
            cls.objects.filter(invoice_number=new_inv_num).exists()
            or DeletedInvoice.objects.filter(invoice_number=new_inv_num).exists()
        ):
            next_seq += 1
            new_inv_num = f"{series_prefix}{next_seq:03d}"

        return new_inv_num

    def save(self, *args, **kwargs):
        if not self.invoice_number:
            prefix = "POS" if self.source == "windows_app" else "WEB"
            self.invoice_number = self.__class__.generate_invoice_number(
                prefix=prefix, is_gst_bill=getattr(self, "is_gst_bill", True)
            )
        if self.customer_address is None:
            self.customer_address = ""
        if self.customer_phone is None:
            self.customer_phone = ""
        if self.notes is None:
            self.notes = ""

        # Auto-compute grand total and balance with discounts/offers
        if self.subtotal is None:
            self.subtotal = Decimal("0.00")
        self.subtotal = Decimal(str(self.subtotal or "0.00"))
        self.tax_amount = Decimal(str(self.tax_amount or "0.00"))
        self.discount_amount = Decimal(str(self.discount_amount or "0.00"))
        self.paid_amount = Decimal(str(self.paid_amount or "0.00"))
        self.grand_total = Decimal(str(self.grand_total or "0.00"))

        # Automatically calculate grand total taking discount into account if not manually overridden
        expected_grand = max(Decimal("0.00"), self.subtotal + self.tax_amount - self.discount_amount)
        if self.grand_total > Decimal("0.00"):
            # If manually specified (or pre-set), retain the custom grand total
            pass
        elif self.subtotal > Decimal("0.00") or self.discount_amount > Decimal("0.00"):
            self.grand_total = expected_grand
        else:
            self.grand_total = Decimal("0.00")

        # Calculate round off if applicable
        if self.taxable_subtotal > Decimal("0.00") and self.grand_total > Decimal("0.00"):
            calc_tax_sum = (self.taxable_subtotal + self.cgst_total + self.sgst_total + self.igst_total)
            if self.round_off == Decimal("0.00") and calc_tax_sum > Decimal("0.00"):
                self.round_off = self.grand_total - calc_tax_sum

        self.balance_amount = max(Decimal("0.00"), self.grand_total - self.paid_amount)
        if self.balance_amount == Decimal("0.00") and self.paid_amount > Decimal("0.00"):
            self.payment_status = "Paid"
        elif self.paid_amount > Decimal("0.00") and self.balance_amount > Decimal("0.00"):
            self.payment_status = "Partial"
        else:
            self.payment_status = "Pending"
        super().save(*args, **kwargs)

    @property
    def return_amount(self):
        """Amount to return to customer when paid amount exceeds grand total"""
        if self.paid_amount and self.grand_total and self.paid_amount > self.grand_total:
            return self.paid_amount - self.grand_total
        return Decimal("0.00")

    @property
    def total_in_words(self):
        """Amount in words (letters) formatted in standard Indian currency system"""
        return amount_to_words_inr(self.grand_total)

    def __str__(self):
        return f"{self.invoice_number} - {self.customer_name} - ₹{self.grand_total} (Bal: ₹{self.balance_amount})"


class PaymentRecord(models.Model):
    """Audit log of individual payment additions (Cash or Online)"""
    invoice = models.ForeignKey(Invoice, on_delete=models.CASCADE, related_name="payments")
    amount = models.DecimalField(max_digits=12, decimal_places=2)
    payment_method = models.CharField(max_length=30, choices=Invoice.PAYMENT_METHODS, default="Cash")
    notes = models.CharField(max_length=200, blank=True, default="")
    created_at = models.DateTimeField(default=timezone.now)

    class Meta:
        ordering = ["-created_at"]

    def __str__(self):
        return f"Payment ₹{self.amount} for {self.invoice.invoice_number} via {self.payment_method}"


class InvoiceItem(models.Model):
    invoice = models.ForeignKey(Invoice, on_delete=models.CASCADE, related_name="items")
    product = models.ForeignKey(Product, on_delete=models.SET_NULL, null=True, blank=True, related_name="invoice_items")
    product_name = models.CharField(max_length=200)
    product_sku = models.CharField(max_length=50, blank=True, default="")
    unit = models.CharField(max_length=20, default="KG")
    unit_price = models.DecimalField(max_digits=12, decimal_places=2)
    quantity = models.DecimalField(max_digits=10, decimal_places=2, default=1.00)
    tax_percent = models.DecimalField(max_digits=5, decimal_places=2, default=0.00)
    tax_amount = models.DecimalField(max_digits=12, decimal_places=2, default=0.00)
    discount_percent = models.DecimalField(max_digits=5, decimal_places=2, default=0.00)
    total_price = models.DecimalField(max_digits=12, decimal_places=2)
    hsn_code = models.CharField(max_length=50, blank=True, default="", help_text="HSN / SAC Code")
    taxable_rate = models.DecimalField(max_digits=12, decimal_places=2, default=Decimal("0.00"), help_text="Taxable Rate per unit without tax")
    taxable_amount = models.DecimalField(max_digits=12, decimal_places=2, default=Decimal("0.00"), help_text="Taxable amount without tax")
    rate_incl_tax = models.DecimalField(max_digits=12, decimal_places=2, default=Decimal("0.00"), help_text="Rate inclusive of tax")
    cgst_rate = models.DecimalField(max_digits=5, decimal_places=2, default=Decimal("0.00"))
    cgst_amount = models.DecimalField(max_digits=12, decimal_places=2, default=Decimal("0.00"))
    sgst_rate = models.DecimalField(max_digits=5, decimal_places=2, default=Decimal("0.00"))
    sgst_amount = models.DecimalField(max_digits=12, decimal_places=2, default=Decimal("0.00"))
    igst_rate = models.DecimalField(max_digits=5, decimal_places=2, default=Decimal("0.00"))
    igst_amount = models.DecimalField(max_digits=12, decimal_places=2, default=Decimal("0.00"))
    item_notes = models.CharField(max_length=200, blank=True, default="", help_text="Serial number or notes")

    def __str__(self):
        return f"{self.product_name} ({self.quantity} {self.unit}) = ₹{self.total_price}"

    @property
    def returned_quantity(self):
        from decimal import Decimal
        res = self.returns.filter(is_deleted=False).aggregate(total=models.Sum("return_quantity"))["total"]
        return res or Decimal("0.00")

    @property
    def remaining_returnable_quantity(self):
        from decimal import Decimal
        return max(Decimal("0.00"), self.quantity - self.returned_quantity)


class StockLog(models.Model):
    """
    Stock Management Audit Ledger:
    Tracks all inventory modifications: billing sales, stock additions, and manual adjustments.
    """
    CHANGE_TYPES = (
        ("BILLING_SALE", "Customer Purchase Sale"),
        ("RESTOCK", "Stock Inward / Addition"),
        ("MANUAL_ADJUSTMENT", "Manual Stock Quantity Adjustment"),
        ("BILLING_RESTORE", "Bill Edit / Stock Restored"),
        ("PRODUCT_RETURN", "Customer Product Return"),
    )

    product = models.ForeignKey(Product, on_delete=models.CASCADE, related_name="stock_logs")
    change_type = models.CharField(max_length=30, choices=CHANGE_TYPES, default="RESTOCK")
    quantity_change = models.DecimalField(max_digits=10, decimal_places=2, help_text="Positive for additions, negative for sales")
    previous_quantity = models.DecimalField(max_digits=10, decimal_places=2, default=0.00)
    new_quantity = models.DecimalField(max_digits=10, decimal_places=2, default=0.00)
    invoice = models.ForeignKey(Invoice, on_delete=models.SET_NULL, null=True, blank=True, related_name="stock_logs")
    supplier = models.ForeignKey(Supplier, on_delete=models.SET_NULL, null=True, blank=True, related_name="stock_logs")
    supplier_name = models.CharField(max_length=200, blank=True, default="")
    supplier_invoice_no = models.CharField(max_length=100, blank=True, default="")
    notes = models.TextField(blank=True, default="")
    created_by = models.CharField(max_length=150, default="Admin")
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-created_at"]

    def __str__(self):
        return f"{self.product.display_name} [{self.change_type}]: {self.quantity_change:+} (Now: {self.new_quantity})"


class ProductReturn(models.Model):
    """
    Tracks customer product returns, restocking, balance adjustments, and cash refunds.
    """
    ADJUSTMENT_CHOICES = (
        ("BALANCE_DUE_REDUCTION", "Balance Due Adjusted"),
        ("CASH_REFUND", "Cash / Payment Refund"),
        ("PARTIAL_ADJUSTMENT", "Balance Adjusted & Refund Given"),
    )

    return_uuid = models.UUIDField(default=uuid.uuid4, unique=True, db_index=True)
    return_number = models.CharField(max_length=50, unique=True, db_index=True)
    client = models.ForeignKey(User, on_delete=models.CASCADE, null=True, blank=True, related_name="product_returns")
    customer = models.ForeignKey(Customer, on_delete=models.SET_NULL, null=True, blank=True, related_name="product_returns")
    customer_name = models.CharField(max_length=150, default="Cash Customer")
    customer_phone = models.CharField(max_length=20, blank=True, default="")
    invoice = models.ForeignKey(Invoice, on_delete=models.CASCADE, related_name="returns")
    invoice_item = models.ForeignKey(InvoiceItem, on_delete=models.SET_NULL, null=True, blank=True, related_name="returns")
    product = models.ForeignKey(Product, on_delete=models.SET_NULL, null=True, blank=True, related_name="returns")
    product_name = models.CharField(max_length=200)
    product_sku = models.CharField(max_length=50, blank=True, default="")
    unit = models.CharField(max_length=20, default="KG")
    unit_price = models.DecimalField(max_digits=12, decimal_places=2, default=0.00)
    return_quantity = models.DecimalField(max_digits=12, decimal_places=2, default=1.00)
    refund_amount = models.DecimalField(max_digits=12, decimal_places=2, default=0.00, help_text="Total value of returned quantity")
    balance_reduced = models.DecimalField(max_digits=12, decimal_places=2, default=0.00, help_text="Amount subtracted from invoice/customer pending balance")
    cash_refunded = models.DecimalField(max_digits=12, decimal_places=2, default=0.00, help_text="Actual refund given back to customer")
    adjustment_type = models.CharField(max_length=30, choices=ADJUSTMENT_CHOICES, default="CASH_REFUND")
    reason = models.CharField(max_length=255, blank=True, default="Customer return")
    created_by = models.CharField(max_length=150, blank=True, default="")
    created_at = models.DateTimeField(default=timezone.now, db_index=True)
    is_deleted = models.BooleanField(default=False, db_index=True)

    class Meta:
        ordering = ["-created_at"]

    @classmethod
    def generate_return_number(cls, date_str=None):
        if not date_str:
            date_str = timezone.localtime().strftime("%Y%m%d")
        prefix = f"RET-{date_str}-"
        last = cls.objects.filter(return_number__startswith=prefix).order_by("-return_number").first()
        if last:
            try:
                seq = int(last.return_number.split("-")[-1]) + 1
            except Exception:
                seq = 1
        else:
            seq = 1
        return f"{prefix}{seq:04d}"

    def __str__(self):
        return f"{self.return_number} - {self.product_name} ({self.return_quantity} {self.unit}) = ₹{self.refund_amount}"


class ActiveUserSession(models.Model):
    """
    Limits concurrent user sessions to a maximum of 5 active devices/persons
    for the single shared business login ID.
    """
    user = models.ForeignKey(User, on_delete=models.CASCADE, related_name="active_sessions")
    session_key = models.CharField(max_length=40, unique=True)
    device_info = models.CharField(max_length=255, default="Desktop/Mobile Browser")
    ip_address = models.CharField(max_length=50, default="127.0.0.1")
    created_at = models.DateTimeField(auto_now_add=True)
    last_activity = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["-last_activity"]

    def __str__(self):
        return f"{self.user.username} session {self.session_key[:8]} ({self.device_info})"


class RegisteredDevice(models.Model):
    """
    Admin-controlled Device Quota Enforcement:
    Tracks approved devices for each client. When an admin specifies a device limit
    (e.g., 5 devices), only up to 5 unique devices can log in.
    Any attempt by a 6th device is strictly BLOCKED.
    """
    DEVICE_TYPES = (
        ("desktop_exe", "Windows Desktop POS (EXE)"),
        ("web_browser", "Web Browser / Mobile"),
    )

    user = models.ForeignKey(User, on_delete=models.CASCADE, related_name="registered_devices")
    device_id = models.CharField(max_length=120, db_index=True, help_text="Unique hardware/device fingerprint")
    device_name = models.CharField(max_length=150, default="POS Terminal")
    device_type = models.CharField(max_length=50, choices=DEVICE_TYPES, default="desktop_exe")
    ip_address = models.CharField(max_length=50, default="127.0.0.1")
    is_active = models.BooleanField(default=True)
    is_verified = models.BooleanField(default=True, help_text="True if admin verified or approved via OTP")
    otp_code = models.CharField(max_length=10, blank=True, default="", help_text="6-digit activation code sent to admin panel")
    otp_created_at = models.DateTimeField(null=True, blank=True)
    otp_failed_attempts = models.IntegerField(default=0, help_text="Count of incorrect OTP attempts")
    last_login = models.DateTimeField(auto_now=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        unique_together = ("user", "device_id")
        ordering = ["-last_login"]

    def __str__(self):
        return f"{self.user.username} - {self.device_name} ({self.device_id[:12]})"

    DAILY_OTP_LIMIT = 5

    @classmethod
    def get_daily_otp_count(cls, user):
        if not user:
            return 0
        today = timezone.localdate()
        return ActivityLog.objects.filter(
            user=user,
            action_type="OTP_QUOTA",
            created_at__date=today,
        ).count()

    @classmethod
    def can_request_otp(cls, user, daily_limit=None):
        limit = daily_limit if daily_limit is not None else cls.DAILY_OTP_LIMIT
        used = cls.get_daily_otp_count(user)
        remaining = max(0, limit - used)
        return (used < limit, used, remaining)

    def generate_otp(self, send_email=True, enforce_limit=True):
        import random
        import hashlib

        allowed, used, _ = self.can_request_otp(self.user)
        if enforce_limit and not allowed:
            raise ValueError(
                f"Daily OTP limit reached (maximum {self.DAILY_OTP_LIMIT} OTP requests per client per day). Please try again tomorrow."
            )

        raw_otp = f"{random.randint(100000, 999999):06d}"
        self.otp_code = hashlib.sha256(raw_otp.encode("utf-8")).hexdigest()
        self.otp_created_at = timezone.now()
        self.otp_failed_attempts = 0
        self.is_verified = False
        self.save()

        # Record quota usage for per-client daily limit (5/day)
        if self.user:
            try:
                ActivityLog.objects.create(
                    user=self.user,
                    username=self.user.username,
                    action_type="OTP_QUOTA",
                    description=f"OTP request #{used + 1}/{self.DAILY_OTP_LIMIT} for device '{self.device_name}' ({self.device_id[:12]}).",
                    ip_address=self.ip_address or "127.0.0.1",
                )
            except Exception:
                pass

        if send_email:
            try:
                from .email_utils import send_otp_email
                send_otp_email(
                    recipient_email=None,
                    otp_code=raw_otp,
                    client_username=self.user.username if self.user else "",
                    device_name=self.device_name,
                    device_id=self.device_id,
                    ip_address=self.ip_address,
                    is_async=True
                )
            except Exception as e:
                import logging
                logging.getLogger("billing.models").warning(f"Auto OTP email trigger notice: {e}")

        return raw_otp

    def verify_otp(self, code):
        """
        Validates the 6-digit OTP code against security rules:
        - 5-Minute strict expiry window
        - Max 5 incorrect attempts before invalidation / lockout
        - Invalidate previous OTP immediately once verified (single-use only)
        - Secure SHA256 hash comparison
        Returns True if authorized, False otherwise.
        """
        if not self.otp_code or not code:
            return False

        # Expiry: Strict 5-minute validity window
        if self.otp_created_at and timezone.now() - self.otp_created_at > timedelta(minutes=5):
            return False

        # Attempt lockout: Max 5 incorrect attempts
        if self.otp_failed_attempts >= 5:
            return False

        import hashlib
        entered_code = str(code).strip()
        code_hash = hashlib.sha256(entered_code.encode("utf-8")).hexdigest()

        if code_hash == self.otp_code or entered_code == self.otp_code:
            self.is_verified = True
            self.is_active = True
            self.otp_code = ""  # Invalidate immediately upon successful verification
            self.otp_failed_attempts = 0
            self.save()
            return True

        self.otp_failed_attempts += 1
        self.save(update_fields=["otp_failed_attempts"])
        return False


class SyncLog(models.Model):
    device_id = models.CharField(max_length=100, db_index=True)
    sync_type = models.CharField(max_length=20)  # 'push' or 'pull'
    records_count = models.IntegerField(default=0)
    status = models.CharField(max_length=20, default="success")
    details = models.TextField(blank=True, default="")
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-created_at"]

    def __str__(self):
        return f"[{self.created_at.strftime('%Y-%m-%d %H:%M')}] {self.device_id} - {self.sync_type} ({self.records_count} records)"


class UserProfile(models.Model):
    """
    Extends standard User with custom attributes including phone, avatar, and role.
    Only users with role='admin' can view or access Admin functions.
    Clients are restricted to billing software only.
    """
    ROLE_CHOICES = (
        ("admin", "Administrator"),
        ("client", "Client User / Staff"),
    )

    BUSINESS_TYPES = (
        ("grocery", "Grocery Shop"),
        ("mobile_computer", "Mobile & Computer Shop"),
    )

    ACCESS_MODES = (
        ("online_offline", "Online & Offline (Web + Desktop App)"),
        ("offline_only", "Offline POS Only (Desktop EXE)"),
        ("online_only", "Online Only (Web Portal)"),
    )

    user = models.OneToOneField(User, on_delete=models.CASCADE, related_name="profile")
    phone = models.CharField(max_length=20, blank=True, default="", help_text="Mobile / Contact number")
    shop_name = models.CharField(max_length=150, blank=True, default="", help_text="Client Business / Shop Name")
    shop_address = models.TextField(blank=True, default="", help_text="Client Business / Shop Address")
    business_type = models.CharField(max_length=30, choices=BUSINESS_TYPES, default="grocery", help_text="Store Business Category")
    access_mode = models.CharField(max_length=30, choices=ACCESS_MODES, default="online_offline", help_text="Platform access permissions")
    device_limit = models.IntegerField(default=5, help_text="Maximum allowed active devices")
    bank_name = models.CharField(max_length=150, blank=True, default="", help_text="Bank Name")
    account_number = models.CharField(max_length=60, blank=True, default="", help_text="Bank Account Number")
    ifsc_code = models.CharField(max_length=30, blank=True, default="", help_text="Bank IFSC Code")
    gst_number = models.CharField(max_length=50, blank=True, default="", help_text="Client Business GSTIN Number")
    invoice_prefix = models.CharField(max_length=20, default="GC", blank=True, help_text="Invoice prefix (e.g. GC for Goutham Computers)")
    state_name = models.CharField(max_length=100, default="Tamil Nadu", blank=True, help_text="State Name")
    state_code = models.CharField(max_length=10, default="33", blank=True, help_text="GST State Code")
    bank_branch = models.CharField(max_length=100, default="SRIVAIKUNDAM", blank=True, help_text="Bank branch name")
    avatar_image = models.ImageField(upload_to="client_avatars/", blank=True, null=True)
    avatar_base64 = models.TextField(blank=True, default="", help_text="Base64 encoded client profile image")
    shop_logo_image = models.ImageField(upload_to="client_logos/", blank=True, null=True)
    shop_logo_base64 = models.TextField(blank=True, default="", help_text="Base64 encoded shop logo")
    role = models.CharField(max_length=20, choices=ROLE_CHOICES, default="client")
    initial_password = models.CharField(max_length=128, blank=True, default="", help_text="Client login password set by Admin")

    # Bill Paper Size & Print Configuration
    PAPER_SIZE_CHOICES = (
        ("80mm", "80mm (3 Inch Thermal Standard - Recommended)"),
        ("58mm", "58mm (2 Inch Thermal Mini)"),
        ("100mm", "100mm (4 Inch Wide Thermal)"),
        ("a5", "A5 Sheet (148mm × 210mm)"),
        ("a4", "A4 Sheet (210mm × 297mm)"),
        ("custom", "Custom Width & Height (தனிப்பயன் அளவு)"),
    )

    PAPER_HEIGHT_MODES = (
        ("auto", "Auto-Fit / Continuous Roll (உள்ளடக்கத்திற்கு ஏற்ப தானாக)"),
        ("fixed", "Fixed Height (நிலையான உயரம்)"),
    )

    print_paper_size = models.CharField(max_length=20, choices=PAPER_SIZE_CHOICES, default="80mm", help_text="Bill paper size")
    print_custom_width_mm = models.DecimalField(max_digits=6, decimal_places=1, default=Decimal("80.0"), help_text="Custom width in mm")
    print_paper_height_mode = models.CharField(max_length=20, choices=PAPER_HEIGHT_MODES, default="auto", help_text="Height mode: auto or fixed")
    print_custom_height_mm = models.DecimalField(max_digits=6, decimal_places=1, null=True, blank=True, help_text="Custom height in mm")
    print_auto_expand_height = models.BooleanField(default=True, help_text="Auto-expand height for longer bills so nothing is cut off")
    print_font_scaling = models.CharField(max_length=20, default="auto", help_text="Font scaling mode")

    is_deleted = models.BooleanField(default=False, db_index=True)
    deleted_at = models.DateTimeField(null=True, blank=True, db_index=True)

    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["user__username"]

    def save(self, *args, **kwargs):
        if self.shop_name and "supermarket" in self.shop_name.lower():
            self.shop_name = self.shop_name.replace("Supermarket", "").replace("supermarket", "").strip()
            if not self.shop_name:
                self.shop_name = "MathanHub"
        super().save(*args, **kwargs)

    def __str__(self):
        return f"{self.user.username} ({self.get_role_display()}) - {self.get_business_type_display()}"

    @property
    def is_admin(self):
        return self.role == "admin" or self.user.is_superuser

    @property
    def avatar_url(self):
        if self.avatar_base64:
            return self.avatar_base64
        if self.avatar_image:
            try:
                return self.avatar_image.url
            except Exception:
                pass
        return ""

    @property
    def shop_logo_url(self):
        if self.shop_logo_base64:
            return self.shop_logo_base64
        if self.shop_logo_image:
            try:
                return self.shop_logo_image.url
            except Exception:
                pass
        return self.avatar_url

    @property
    def effective_paper_width_mm(self):
        preset_widths = {
            "58mm": Decimal("58.0"),
            "80mm": Decimal("80.0"),
            "100mm": Decimal("100.0"),
            "a5": Decimal("148.0"),
            "a4": Decimal("210.0"),
        }
        if self.print_paper_size == "custom" and self.print_custom_width_mm:
            return self.print_custom_width_mm
        return preset_widths.get(self.print_paper_size, Decimal("80.0"))

    @property
    def effective_paper_height_mm(self):
        preset_heights = {
            "a5": Decimal("210.0"),
            "a4": Decimal("297.0"),
        }
        if self.print_paper_height_mode == "fixed":
            if self.print_custom_height_mm:
                return self.print_custom_height_mm
            return preset_heights.get(self.print_paper_size, Decimal("210.0"))
        return None

    @property
    def paper_dimensions_display(self):
        w = f"{self.effective_paper_width_mm}mm"
        if self.print_paper_height_mode == "auto":
            return f"{w} × Auto-Fit (Continuous)"
        h = f"{self.effective_paper_height_mm or 210}mm"
        expand = " + Auto-Expand" if self.print_auto_expand_height else ""
        return f"{w} × {h}{expand}"


class ActivityLog(models.Model):
    """
    Primary Cloud Database storage for all important application activities.
    Visible only to Administrators inside the Admin Panel.
    Can be exported to a TXT file on demand.
    """
    ACTION_CHOICES = (
        ("LOGIN", "User Login"),
        ("LOGOUT", "User Logout"),
        ("INVOICE_CREATE", "Invoice Created"),
        ("PAYMENT_UPDATE", "Payment Updated"),
        ("DISCOUNT_APPLIED", "Offer / Discount Applied"),
        ("PRODUCT_ADD", "Product Added"),
        ("PRODUCT_EDIT", "Product Edited"),
        ("PRODUCT_DELETE", "Product Removed"),
        ("CUSTOMER_ADD", "Customer Added"),
        ("CUSTOMER_EDIT", "Customer Altered"),
        ("USER_CREATE", "User Created"),
        ("USER_EDIT", "User Account Edited"),
        ("USER_DELETE", "User Account Deleted"),
        ("SESSION_REVOKE", "Device Session Disconnected"),
        ("PASSWORD_CHANGE", "Password Reset"),
        ("INVOICE_EDIT", "Invoice Altered / Edited"),
        ("DATA_CLEANUP", "Data Cleanup"),
        ("COMPANY_UPDATE", "Company Profile & Branding Updated"),
        ("BRANCH_CREATE", "Shop Branch Created"),
        ("BRANCH_EDIT", "Shop Branch Updated"),
        ("BRANCH_DELETE", "Shop Branch Deleted"),
        ("STOCK_ADD", "Stock Inward / Added"),
        ("STOCK_UPDATE", "Stock Quantity Adjusted"),
        ("CUSTOMER_DELETE", "Customer Record Deleted"),
        ("UPDATE_PUBLISH", "Software Update Published"),
        ("PROFILE_UPDATE", "Client Profile & Business Details Updated"),
        ("REPORT_EXPORT", "Statement / Sales Report Exported"),
        ("DEVICE_REGISTER", "Device Registered / Activated"),
        ("DEVICE_REVOKE", "Device Access Revoked"),
        ("DEVICE_LIMIT_BLOCKED", "Device Quota Exceeded Blocked"),
        ("DEVICE_OTP", "New Device Verification OTP"),
        ("DEVICE_VERIFY", "Device OTP Verified & Approved"),
        ("RECYCLE_BIN_DELETE", "Item Moved to Recycle Bin"),
        ("RECYCLE_BIN_RESTORE", "Item Restored from Recycle Bin"),
        ("RECYCLE_BIN_PURGE", "Item Permanently Deleted"),
        ("PRINT_CONFIG_UPDATE", "Bill Paper Size & Print Configuration Updated"),
        ("EMPTY_BILL_CONVERT", "Bill Emptied (Invoice Number Retained)"),
        ("EMPTY_BILL_FILL", "Empty Bill Filled & Saved"),
        ("PURCHASE_ADD", "Purchase Bill Recorded"),
        ("PURCHASE_EDIT", "Purchase Bill Updated"),
        ("PURCHASE_DELETE", "Purchase Bill Moved to Recycle Bin"),
        ("CLOUD_CONFIG_UPDATE", "AIC Cloud Server URL Configured"),
    )

    user = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True, related_name="activity_logs")
    username = models.CharField(max_length=150, default="System")
    action_type = models.CharField(max_length=50, choices=ACTION_CHOICES, db_index=True)
    description = models.TextField()
    ip_address = models.CharField(max_length=50, blank=True, default="127.0.0.1")
    created_at = models.DateTimeField(auto_now_add=True, db_index=True)

    class Meta:
        ordering = ["-created_at"]

    def __str__(self):
        return f"[{self.created_at.strftime('%Y-%m-%d %H:%M:%S')}] {self.username} - {self.action_type}: {self.description[:40]}"


def log_activity(request_or_user, action_type, description, ip_address=None):
    """
    Records an application activity directly into the cloud database (main record).
    Visible only inside the Admin Panel.
    """
    try:
        user = None
        username = "System"
        ip = ip_address or "127.0.0.1"

        if hasattr(request_or_user, "user"):
            req = request_or_user
            if req.user.is_authenticated:
                user = req.user
                username = req.user.username
            else:
                username = req.POST.get("username", "Anonymous")
            fwd = req.META.get("HTTP_X_FORWARDED_FOR")
            if fwd:
                ip = fwd.split(",")[0].strip()
            else:
                ip = req.META.get("REMOTE_ADDR", "127.0.0.1")
        elif hasattr(request_or_user, "username"):
            user = request_or_user
            username = user.username

        ActivityLog.objects.create(
            user=user,
            username=username,
            action_type=action_type,
            description=description,
            ip_address=ip[:50] if ip else "127.0.0.1",
        )
    except Exception:
        pass


from django.db.models.signals import post_save
from django.dispatch import receiver

@receiver(post_save, sender=User)
def create_or_save_user_profile(sender, instance, created, **kwargs):
    """Auto-creates or updates UserProfile for every user"""
    if created:
        role = "admin" if instance.is_superuser else "client"
        UserProfile.objects.get_or_create(user=instance, defaults={"role": role})
    elif hasattr(instance, "profile"):
        instance.profile.save()


class CompanySettings(models.Model):
    """
    Company Profile & Receipt Branding:
    - Company Name, Address, Phone, Email, GST Number
    - Header Logo Image & Watermark Image
    - Base64 encoded cache for offline / standalone EXE portability
    """
    company_name = models.CharField(max_length=200, default="MathanHub")
    address = models.TextField(blank=True, default="Main Market Road, Commercial Complex")
    phone = models.CharField(max_length=50, blank=True, default="+91 98765 43210")
    email = models.CharField(max_length=100, blank=True, default="contact@smartbilling.local")
    gst_number = models.CharField(max_length=50, blank=True, default="")
    invoice_prefix = models.CharField(max_length=20, default="GC", blank=True, help_text="Invoice prefix (e.g. GC)")
    state_name = models.CharField(max_length=100, default="Tamil Nadu", blank=True, help_text="State Name")
    state_code = models.CharField(max_length=10, default="33", blank=True, help_text="State Code")
    bank_branch = models.CharField(max_length=100, default="SRIVAIKUNDAM", blank=True, help_text="Bank branch name")
    bank_name = models.CharField(max_length=150, blank=True, default="State Bank of India", help_text="Bank Name")
    account_number = models.CharField(max_length=60, blank=True, default="30294819283", help_text="Bank Account Number")
    ifsc_code = models.CharField(max_length=30, blank=True, default="SBIN0001234", help_text="Bank IFSC Code")
    logo_image = models.ImageField(upload_to="company_logos/", blank=True, null=True)
    watermark_image = models.ImageField(upload_to="company_watermarks/", blank=True, null=True)
    logo_base64 = models.TextField(blank=True, default="")
    watermark_base64 = models.TextField(blank=True, default="")
    auto_delete_days = models.IntegerField(default=45, help_text="Auto-delete customer data older than X days")
    locked_client_username = models.CharField(
        max_length=150,
        blank=True,
        default="",
        help_text="If set, only this client username (and Admin) can log in"
    )
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name = "Company Profile & Branding"
        verbose_name_plural = "Company Profile & Branding"

    @classmethod
    def get_settings(cls):
        obj, _ = cls.objects.get_or_create(id=1)
        needs_save = False
        if obj.company_name and "supermarket" in obj.company_name.lower():
            obj.company_name = obj.company_name.replace("Supermarket", "").replace("supermarket", "").strip()
            if not obj.company_name:
                obj.company_name = "MathanHub"
            needs_save = True
        if obj.email and "supermarket" in obj.email.lower():
            obj.email = "contact@mathanhub.com"
            needs_save = True
        if needs_save:
            obj.save()
        return obj

    @property
    def logo_data_url(self):
        if self.logo_base64:
            return self.logo_base64
        if self.logo_image:
            try:
                return self.logo_image.url
            except Exception:
                pass
        return ""

    @property
    def watermark_data_url(self):
        if self.watermark_base64:
            return self.watermark_base64
        if self.watermark_image:
            try:
                return self.watermark_image.url
            except Exception:
                pass
        return ""

    def __str__(self):
        return self.company_name


def purge_old_customer_data(days=None):
    """
    Automatic customer data deletion is DISABLED:
    Customer records must NOT be automatically deleted based on date;
    all customer records and invoices are permanently retained unless
    the admin explicitly chooses to manually delete a customer record.
    """
    return 0


class SoftwareUpdate(models.Model):
    """
    Software Updates Published by Administrator:
    Notifies all client terminals of published updates with non-disruptive update workflow.
    """
    version = models.CharField(max_length=50, default="v2.5.0")
    title = models.CharField(max_length=200, default="System Improvements & Updates")
    release_notes = models.TextField(blank=True, default="")
    is_published = models.BooleanField(default=True)
    created_at = models.DateTimeField(auto_now_add=True)
    published_at = models.DateTimeField(default=timezone.now)

    class Meta:
        ordering = ["-created_at"]

    def __str__(self):
        return f"{self.version} - {self.title} ({'Published' if self.is_published else 'Draft'})"

    @classmethod
    def get_latest_update(cls):
        try:
            from .version import APP_VERSION, APP_TITLE, APP_RELEASE_NOTES
            latest = cls.objects.filter(is_published=True).order_by("-created_at").first()
            if not latest or latest.version != APP_VERSION:
                latest, _ = cls.objects.update_or_create(
                    version=APP_VERSION,
                    defaults={
                        "title": APP_TITLE,
                        "release_notes": APP_RELEASE_NOTES,
                        "is_published": True,
                    }
                )
            return latest
        except Exception:
            return cls.objects.filter(is_published=True).order_by("-created_at").first()


class SavedReport(models.Model):
    """
    Generated / Exported business reports with Recycle Bin (3-day recovery) support.
    """
    REPORT_TYPES = (
        ("sales", "Sales Report"),
        ("gst", "GST Tax Report"),
        ("customer", "Customer Outstanding Statement"),
        ("inventory", "Inventory & Stock Report"),
        ("profit_loss", "Profit & Loss Statement"),
    )

    client = models.ForeignKey(User, on_delete=models.CASCADE, null=True, blank=True, related_name="saved_reports")
    report_name = models.CharField(max_length=200)
    report_type = models.CharField(max_length=50, choices=REPORT_TYPES, default="sales")
    date_range_label = models.CharField(max_length=150, default="")
    total_amount = models.DecimalField(max_digits=12, decimal_places=2, default=Decimal("0.00"))
    records_count = models.IntegerField(default=0)
    parameters_json = models.TextField(blank=True, default="{}")
    is_deleted = models.BooleanField(default=False, db_index=True)
    deleted_at = models.DateTimeField(null=True, blank=True, db_index=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-created_at"]

    def __str__(self):
        return f"{self.report_name} ({self.created_at.strftime('%Y-%m-%d')})"


def purge_expired_deleted_items(days=3):
    """
    Automatically and permanently deletes soft-deleted records (Invoices, Customers, Products, Purchases, SavedReports)
    whose deleted_at is older than 3 days (72 hours).
    Expired items are permanently removed from the database for both admin and client.
    """
    cutoff = timezone.now() - timedelta(days=days)
    purged_counts = {
        "invoices": 0,
        "customers": 0,
        "products": 0,
        "purchases": 0,
        "saved_reports": 0,
    }

    try:
        # 1. Expired Invoices (>3 days)
        expired_invoices = Invoice.objects.filter(is_deleted=True, deleted_at__lte=cutoff)
        purged_counts["invoices"] = expired_invoices.count()
        if purged_counts["invoices"] > 0:
            for inv in expired_invoices:
                DeletedInvoice.objects.update_or_create(
                    invoice_uuid=str(inv.invoice_uuid),
                    defaults={"invoice_number": inv.invoice_number, "client": inv.client, "deleted_at": timezone.now()}
                )
                inv.items.all().delete()
                inv.payments.all().delete()
            expired_invoices.delete()

        # 2. Expired Customers (>3 days)
        expired_customers = Customer.objects.filter(is_deleted=True, deleted_at__lte=cutoff)
        purged_counts["customers"] = expired_customers.count()
        if purged_counts["customers"] > 0:
            expired_customers.delete()

        # 3. Expired Products (>3 days)
        expired_products = Product.objects.filter(is_deleted=True, deleted_at__lte=cutoff)
        purged_counts["products"] = expired_products.count()
        if purged_counts["products"] > 0:
            for p in expired_products:
                DeletedProduct.objects.update_or_create(
                    sku=p.sku,
                    client=p.client,
                    defaults={"name": p.display_name, "deleted_at": timezone.now()}
                )
            expired_products.delete()

        # 4. Expired Purchases (>3 days)
        expired_purchases = Purchase.objects.filter(is_deleted=True, deleted_at__lte=cutoff)
        purged_counts["purchases"] = expired_purchases.count()
        if purged_counts["purchases"] > 0:
            expired_purchases.delete()

        # 5. Expired SavedReports (>3 days)
        expired_reports = SavedReport.objects.filter(is_deleted=True, deleted_at__lte=cutoff)
        purged_counts["saved_reports"] = expired_reports.count()
        if purged_counts["saved_reports"] > 0:
            expired_reports.delete()
    except Exception:
        pass

    return purged_counts


class DeletedClient(models.Model):
    """
    Tracks deleted client accounts so that cloud and desktop synchronization
    cycles never accidentally recreate or revive deleted clients.
    """
    username = models.CharField(max_length=150, unique=True, db_index=True)
    deleted_at = models.DateTimeField(default=timezone.now, db_index=True)

    class Meta:
        ordering = ["-deleted_at"]

    def __str__(self):
        return f"DeletedClient: {self.username} ({self.deleted_at})"


class DeletedProduct(models.Model):
    """
    Tracks deleted product SKUs and client ownership so that cloud and desktop synchronization
    cycles never accidentally recreate or revive deleted products under any circumstances.
    """
    sku = models.CharField(max_length=50, db_index=True)
    client = models.ForeignKey(User, on_delete=models.CASCADE, null=True, blank=True, related_name="deleted_products")
    name = models.CharField(max_length=200, blank=True, default="")
    deleted_at = models.DateTimeField(default=timezone.now, db_index=True)

    class Meta:
        ordering = ["-deleted_at"]
        unique_together = [("client", "sku")]

    def __str__(self):
        return f"DeletedProduct: {self.sku} ({self.deleted_at})"


class DeletedInvoice(models.Model):
    """
    Tracks deleted invoice UUIDs and client ownership so that cloud and desktop synchronization
    cycles accurately reflect invoice deletions across all devices without accidental resurrection or data loss.
    """
    invoice_uuid = models.CharField(max_length=64, db_index=True)
    invoice_number = models.CharField(max_length=50, blank=True, default="")
    client = models.ForeignKey(User, on_delete=models.CASCADE, null=True, blank=True, related_name="deleted_invoices")
    deleted_at = models.DateTimeField(default=timezone.now, db_index=True)

    class Meta:
        ordering = ["-deleted_at"]
        unique_together = [("client", "invoice_uuid")]

    def __str__(self):
        return f"DeletedInvoice: {self.invoice_number} ({self.invoice_uuid})"


