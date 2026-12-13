import pandas as pd
import numpy as np
from typing import Dict, List, Any, Optional
from schemas import CustomerCategory
import io
import re

try:
    import PyPDF2
    import pdfplumber
except ImportError:
    PyPDF2 = None
    pdfplumber = None


def detect_columns(file_content: bytes, filename: str) -> List[str]:
    """
    Detect column headers from uploaded file.
    
    Returns:
        List of column names found in the file
    """
    filename_lower = filename.lower()
    
    try:
        if filename_lower.endswith('.csv'):
            df = pd.read_csv(io.BytesIO(file_content), nrows=0)
        elif filename_lower.endswith(('.xlsx', '.xls')):
            df = pd.read_excel(io.BytesIO(file_content), nrows=0)
        elif filename_lower.endswith('.pdf'):
            if not pdfplumber:
                raise ValueError("PDF support not available")
            df = _parse_pdf_file(file_content)
        else:
            raise ValueError("Unsupported file format")
        
        return df.columns.tolist()
    except Exception as e:
        raise ValueError(f"Failed to detect columns: {str(e)}")


def _percentile_rank(series: pd.Series, higher_is_better: bool = True) -> pd.Series:
    """
    Compute continuous empirical percentile rank in (0, 1].
    Handles N=1 and zero-variance columns cleanly without qcut BinEdges errors.
    """
    n = len(series)
    if n == 0:
        return pd.Series(dtype=float, index=series.index)
    if series.nunique(dropna=False) <= 1:
        return pd.Series(0.5, index=series.index, dtype=float)

    ranks = series.rank(method="average")
    if higher_is_better:
        return (ranks / float(n)).clip(lower=1.0 / n, upper=1.0)
    return (1.0 - (ranks - 1.0) / float(n)).clip(lower=1.0 / n, upper=1.0)


def compute_dynamic_rfm_b(
    df: pd.DataFrame,
    cust_gaps: Optional[Dict[str, float]] = None,
    g_store: Optional[float] = None,
    upload_cycle: str = "monthly",
) -> tuple[pd.DataFrame, Dict[str, Any]]:
    """
    Adaptive Percentile RFM+B Segmentation Engine (Option A).

    Replaces hardcoded score cutoffs (12, 4, 5..11) and brittle qcut bins with:
      - Empirical percentile ranks p_r, p_f, p_m, p_b in (0, 1]
      - Composite value_score = (p_r + p_f + p_m) / 3
      - Data-driven Inter-Purchase Time (IPT) + Median/MAD churn threshold
      - Outlier-resistant Q3 (75th percentile) bulkiness threshold
      - Backward-compatible 1..5 integer scores (r_score..b_score, rfm_score)
    """
    out = df.copy()
    if out.empty:
        return out, {}

    out["recency_days"] = pd.to_numeric(
        out["recency_days"] if "recency_days" in out.columns else out.get("recency_raw", 0),
        errors="coerce",
    ).fillna(0).clip(lower=0)
    out["frequency"] = pd.to_numeric(out.get("frequency", 1), errors="coerce").fillna(1).clip(lower=1)
    out["monetary"] = pd.to_numeric(out.get("monetary", 0), errors="coerce").fillna(0).clip(lower=0)
    out["bulkiness"] = pd.to_numeric(out.get("bulkiness", 0), errors="coerce").fillna(0).clip(lower=0)

    # Continuous empirical percentile ranks in (0, 1]
    out["p_r"] = _percentile_rank(out["recency_days"], higher_is_better=False)
    out["p_f"] = _percentile_rank(out["frequency"], higher_is_better=True)
    out["p_m"] = _percentile_rank(out["monetary"], higher_is_better=True)
    out["p_b"] = _percentile_rank(out["bulkiness"], higher_is_better=True)

    # Composite value score
    out["value_score"] = (out["p_r"] + out["p_f"] + out["p_m"]) / 3.0

    # Backward-compatible 1..5 integer scores derived smoothly from percentiles
    out["r_score"] = np.ceil(out["p_r"] * 5.0).clip(1, 5).astype(int)
    out["f_score"] = np.ceil(out["p_f"] * 5.0).clip(1, 5).astype(int)
    out["m_score"] = np.ceil(out["p_m"] * 5.0).clip(1, 5).astype(int)
    out["b_score"] = np.ceil(out["p_b"] * 5.0).clip(1, 5).astype(int)
    out["rfm_score"] = (out["r_score"] + out["f_score"] + out["m_score"]).astype(int)

    # Dynamic store-level thresholds
    p80_value = float(out["value_score"].quantile(0.80))
    p25_value = float(out["value_score"].quantile(0.25))
    q3_bulkiness = float(out["bulkiness"].quantile(0.75))
    med_recency = float(out["recency_days"].median())
    mad_recency = float((out["recency_days"] - med_recency).abs().median())
    sigma_mad = 1.4826 * mad_recency

    # Dynamic IPT + MAD churn threshold
    ipt_candidates = [2.0 * med_recency, med_recency + 1.5 * sigma_mad]
    if g_store is not None and g_store > 0:
        ipt_candidates.append(2.0 * float(g_store))
    base_churn_thresh = max(ipt_candidates)

    # Zero-spread recency guard: if nearly everyone bought on the same latest day,
    # fall back to the shop's upload_cycle window instead of a 0-day churn threshold.
    if base_churn_thresh < 2.0:
        cycle_floor = 7.0 if str(upload_cycle).lower() == "weekly" else 30.0
        base_churn_thresh = max(base_churn_thresh, cycle_floor)

    eps = 1e-9
    cust_gaps_map = cust_gaps or {}
    high_tier_prev = {
        CustomerCategory.VIP.value,
        CustomerCategory.LOYAL_FREQUENT.value,
        CustomerCategory.POTENTIAL_BULK.value,
    }

    segments: List[str] = []
    churn_thresholds: List[float] = []
    is_churning_flags: List[bool] = []

    for _, row in out.iterrows():
        cid = str(row.get("customer_id", "")) if "customer_id" in out.columns else ""
        rec_days = float(row["recency_days"])
        freq = float(row["frequency"])
        p_f = float(row["p_f"])
        p_m = float(row["p_m"])
        p_b = float(row["p_b"])
        val = float(row["value_score"])

        g_i = cust_gaps_map.get(cid)
        cust_thresh = max(base_churn_thresh, 1.5 * float(g_i)) if (g_i is not None and g_i > 0) else base_churn_thresh
        is_churning = rec_days > cust_thresh

        hist_val = 0.5 * (p_f + p_m)
        prev_seg = str(row.get("previous_segment") or "").lower()
        was_high_tier = prev_seg in high_tier_prev

        # 1. VIP Champions — top 20% composite value, strong M or F, active, repeat buyer
        if val >= p80_value - eps and max(p_m, p_f) >= 0.60 - eps and not is_churning and freq >= 2:
            seg = CustomerCategory.VIP.value

        # 2. At-Risk — exceeded dynamic IPT churn window with meaningful historical equity
        #    (guards against tied frequency==1 low-spend walk-ins getting avg rank 0.50)
        elif is_churning and (
            was_high_tier
            or (freq >= 2 and (max(p_f, p_m) >= 0.50 - eps or hist_val >= 0.40 - eps))
            or p_m >= 0.60 - eps
        ):
            seg = CustomerCategory.AT_RISK.value

        # 3. Potential Bulk — top-25% basket size (dominant bulk behavior) & active
        elif p_b >= 0.75 - eps and p_b >= p_f - eps and val >= p25_value - eps and not is_churning and float(row["bulkiness"]) > 0:
            seg = CustomerCategory.POTENTIAL_BULK.value

        # 4. Loyal / High-Value Regular — rescues both daily habit shoppers and high-spend single-item buyers
        elif (p_f >= 0.60 - eps or p_m >= 0.60 - eps) and not is_churning and (freq >= 2 or p_m >= 0.80 - eps):
            seg = CustomerCategory.LOYAL_FREQUENT.value

        # 5. Occasional (Boring) baseline
        else:
            seg = CustomerCategory.BORING.value

        segments.append(seg)
        churn_thresholds.append(round(cust_thresh, 2))
        is_churning_flags.append(bool(is_churning))

    out["segment"] = segments
    out["category"] = segments
    out["churn_threshold_days"] = churn_thresholds
    out["is_churning"] = is_churning_flags

    diagnostics = {
        "method": "Adaptive Percentile RFM+B (Option A)",
        "p80_value_score": round(p80_value, 4),
        "p25_value_score": round(p25_value, 4),
        "q3_bulkiness": round(q3_bulkiness, 4),
        "median_recency_days": round(med_recency, 2),
        "mad_recency_days": round(mad_recency, 2),
        "g_store_days": round(float(g_store), 2) if g_store is not None else None,
        "base_churn_threshold_days": round(base_churn_thresh, 2),
    }
    return out, diagnostics


def classify_customers_rfm(
    df: pd.DataFrame,
    column_mapping: Optional[Dict[str, str]] = None,
    today: Optional[pd.Timestamp] = None,
    upload_cycle: str = "monthly",
) -> tuple[pd.DataFrame, Dict[str, int], Dict[str, Any]]:
    """
    Adaptive Percentile RFM+B Segmentation for standalone/summary customer DataFrames.
    Shares the exact same core engine (compute_dynamic_rfm_b) as insights_service.py.
    """
    # Apply column mapping if provided
    if column_mapping:
        df = df.rename(columns={v: k for k, v in column_mapping.items() if v in df.columns})
    else:
        df = df.copy()

    # Handle field name variations
    if 'quantity' in df.columns and 'total_quantity' not in df.columns:
        df['total_quantity'] = df['quantity']
    if 'total_spent' in df.columns and 'order_value' not in df.columns:
        df['order_value'] = df['total_spent']

    # Ensure required columns exist with defaults
    if 'purchase_count' not in df.columns:
        df['purchase_count'] = 1
    if 'order_value' not in df.columns:
        df['order_value'] = 0
    if 'total_quantity' not in df.columns:
        df['total_quantity'] = 0
    if 'last_transaction_date' not in df.columns:
        df['last_transaction_date'] = pd.Timestamp.now()

    # Convert to numeric types
    df['purchase_count'] = pd.to_numeric(df['purchase_count'], errors='coerce').fillna(1).clip(lower=1)
    df['order_value'] = pd.to_numeric(df['order_value'], errors='coerce').fillna(0).clip(lower=0)
    df['total_quantity'] = pd.to_numeric(df['total_quantity'], errors='coerce').fillna(0).clip(lower=0)

    # Parse last transaction date
    df['last_transaction_date'] = pd.to_datetime(df['last_transaction_date'], errors='coerce')

    if today is None or pd.isna(today):
        today = df['last_transaction_date'].max()
        if pd.isna(today):
            today = pd.Timestamp.now()

    df['last_transaction_date'] = df['last_transaction_date'].fillna(today)

    # ==== PHASE 1: FEATURE ENGINEERING (Raw Metrics) ====
    df['recency_days'] = (today - df['last_transaction_date']).dt.days.clip(lower=0)
    df['recency_raw'] = df['recency_days']
    df['recency'] = df['recency_days']  # alias kept for downstream compatibility
    df['frequency'] = df['purchase_count']
    df['monetary'] = df['order_value']
    df['bulkiness'] = (df['total_quantity'] / df['frequency'].clip(lower=1)).fillna(0)

    # ==== PHASES 2 & 3: DYNAMIC PERCENTILE SCORING & SEGMENTATION ====
    df, diag = compute_dynamic_rfm_b(df, upload_cycle=upload_cycle)

    # Calculate classification counts
    classifications = df['category'].value_counts().to_dict()

    # Calculate metrics for transparency
    rfm_info = {
        **diag,
        'recency_mean': float(df['recency'].mean()),
        'frequency_mean': float(df['frequency'].mean()),
        'monetary_mean': float(df['monetary'].mean()),
        'bulkiness_mean': float(df['bulkiness'].mean()),
        'bulkiness_median': float(df['bulkiness'].median()),
        'store_avg_bulkiness': float(df['bulkiness'].mean()),
        'segment_distribution': {
            'VIP': int((df['segment'] == CustomerCategory.VIP.value).sum()),
            'At-Risk': int((df['segment'] == CustomerCategory.AT_RISK.value).sum()),
            'Potential (Bulk)': int((df['segment'] == CustomerCategory.POTENTIAL_BULK.value).sum()),
            'Loyal (Frequent)': int((df['segment'] == CustomerCategory.LOYAL_FREQUENT.value).sum()),
            'Boring': int((df['segment'] == CustomerCategory.BORING.value).sum())
        },
        'rfm_score_distribution': {
            '12-15': int((df['rfm_score'] >= 12).sum()),
            '8-11': int(((df['rfm_score'] >= 8) & (df['rfm_score'] < 12)).sum()),
            '5-7': int(((df['rfm_score'] >= 5) & (df['rfm_score'] < 8)).sum()),
            '3-4': int((df['rfm_score'] < 5).sum())
        }
    }

    return df, classifications, rfm_info


def classify_customers_dynamic(
    df: pd.DataFrame,
    column_mapping: Optional[Dict[str, str]] = None,
    percentile: int = 70
) -> tuple[pd.DataFrame, Dict[str, int], Dict[str, Any]]:
    """
    DEPRECATED: Use classify_customers_rfm instead.
    Kept for backward compatibility.
    """
    return classify_customers_rfm(df, column_mapping)


def classify_customers(df: pd.DataFrame) -> tuple[pd.DataFrame, Dict[str, int]]:
    """
    DEPRECATED: Backward-compatible classification function.
    Use classify_customers_rfm for new implementations.
    """
    df_result, classifications, _ = classify_customers_rfm(df, None)
    return df_result, classifications


def parse_csv_file(
    file_content: bytes,
    filename: str,
    column_mapping: Optional[Dict[str, str]] = None
) -> pd.DataFrame:
    """
    Parse uploaded CSV/Excel/PDF file and extract customer data.
    
    Args:
        file_content: Raw file bytes
        filename: Original filename
        column_mapping: User-provided mapping of their columns to standard names
            e.g., {"name": "Customer_Full_Name", "phone": "Mobile_No"}
    """
    filename_lower = filename.lower()
    
    if filename_lower.endswith('.csv'):
        df = pd.read_csv(io.BytesIO(file_content))
    
    elif filename_lower.endswith(('.xlsx', '.xls')):
        df = pd.read_excel(io.BytesIO(file_content))
    
    elif filename_lower.endswith('.pdf'):
        if not pdfplumber:
            raise ValueError("PDF support not available. Please install pdfplumber.")
        df = _parse_pdf_file(file_content)
    
    else:
        raise ValueError("Unsupported file format. Please upload CSV, Excel (.xlsx, .xls) or PDF file.")
    
    # If user provided column mapping, use it
    if column_mapping:
        # Apply user's column mapping
        df = df.rename(columns={v: k for k, v in column_mapping.items() if v in df.columns})
    else:
        # Standardize column names
        df.columns = df.columns.str.lower().str.strip().str.replace(' ', '_')
        
        # Map common column variations to standard names (auto-detection)
        auto_mapping = {
            'customer_name': 'name',
            'customer': 'name',
            'full_name': 'name',
            'phone_number': 'phone',
            'mobile': 'phone',
            'contact': 'phone',
            'email_address': 'email',
            'quantity': 'total_quantity',
            'qty': 'total_quantity',
            'orders': 'purchase_count',
            'order_count': 'purchase_count',
            'amount': 'order_value',
            'total_amount': 'order_value',
            'value': 'order_value',
        }
        
        df.rename(columns=auto_mapping, inplace=True)
    
    # Validate required columns
    required_cols = ['name', 'phone']
    missing_cols = [col for col in required_cols if col not in df.columns]
    
    if missing_cols:
        raise ValueError(
            f"Missing required columns: {', '.join(missing_cols)}. "
            f"Available columns: {', '.join(df.columns.tolist())}"
        )
    
    # Clean phone numbers - remove spaces, dashes, parentheses
    if 'phone' in df.columns:
        df['phone'] = df['phone'].astype(str).str.replace(r'[\s\-\(\)]', '', regex=True)
    
    # Fill missing values
    if 'email' not in df.columns:
        df['email'] = ''
    
    # Handle both frontend and backend field naming conventions
    if 'total_quantity' not in df.columns and 'quantity' not in df.columns:
        df['total_quantity'] = 0
    
    if 'purchase_count' not in df.columns:
        df['purchase_count'] = 1
    
    if 'order_value' not in df.columns and 'total_spent' not in df.columns:
        df['order_value'] = 0
    
    # CRITICAL: Convert numeric columns to proper types (handle both naming conventions)
    numeric_columns = ['total_quantity', 'quantity', 'purchase_count', 'order_value', 'total_spent']
    for col in numeric_columns:
        if col in df.columns:
            # Different default values based on column type
            if col == 'purchase_count':
                default_val = 1
            else:
                default_val = 0
            df[col] = pd.to_numeric(df[col], errors='coerce').fillna(default_val)
    
    return df


def _parse_pdf_file(file_content: bytes) -> pd.DataFrame:
    """
    Extract tabular data from PDF file.
    """
    if not pdfplumber:
        raise ValueError("pdfplumber library not installed")
    
    try:
        # Try using pdfplumber to extract tables
        with pdfplumber.open(io.BytesIO(file_content)) as pdf:
            all_tables = []
            
            for page in pdf.pages:
                tables = page.extract_tables()
                for table in tables:
                    if table and len(table) > 1:  # Has header and data
                        # Convert to DataFrame
                        df_table = pd.DataFrame(table[1:], columns=table[0])
                        all_tables.append(df_table)
            
            if not all_tables:
                raise ValueError("No tables found in PDF")
            
            # Combine all tables
            df = pd.concat(all_tables, ignore_index=True)
            
            # Clean up None values
            df = df.fillna('')
            
            return df
    
    except Exception as e:
        # Fallback: Try to extract text and parse
        try:
            with pdfplumber.open(io.BytesIO(file_content)) as pdf:
                text = ''
                for page in pdf.pages:
                    text += page.extract_text() + '\n'
                
                # Try to parse text as CSV-like data
                lines = [line.strip() for line in text.split('\n') if line.strip()]
                
                if len(lines) < 2:
                    raise ValueError("PDF does not contain enough data")
                
                # Assume first line is header
                header = re.split(r'\s{2,}|\t', lines[0])
                data = []
                
                for line in lines[1:]:
                    row = re.split(r'\s{2,}|\t', line)
                    if len(row) == len(header):
                        data.append(row)
                
                if not data:
                    raise ValueError("Could not parse PDF data")
                
                df = pd.DataFrame(data, columns=header)
                return df
        
        except Exception as parse_error:
            raise ValueError(
                f"Failed to extract data from PDF: {str(parse_error)}. "
                "Please ensure the PDF contains a table with customer data."
            )

def _sanitize_hydration_value(val: Any) -> str:
    """Normalize None / 'None' / NaN values into empty string cleanly."""
    if val is None:
        return ""
    if isinstance(val, float) and np.isnan(val):
        return ""
    s = str(val).strip()
    if s in ("None", "none", "nan", "NaN", "null"):
        return ""
    return s


def hydrate_template(template: str, customer_data: Dict[str, Any]) -> str:
    """
    Unified WhatsApp template hydration engine:
      1. Sanitizes None / 'None' / NaN to '' (prevents literal 'None' in WhatsApp messages).
      2. Supports conditional blocks: {{#if var}}...{{/if}} (strips cleanly when var is empty).
      3. Supports inline fallbacks: {{var | fallback text}}.
      4. Preserves legacy aliases (name <-> customer_name, category <-> favorite_category).
      5. Collapses dangling blank lines after optional block removal.
    """
    if not template:
        return ""

    clean: Dict[str, str] = {k: _sanitize_hydration_value(v) for k, v in (customer_data or {}).items()}
    # Bidirectional aliases between legacy and current variable names
    if clean.get("customer_name") and not clean.get("name"):
        clean["name"] = clean["customer_name"]
    elif clean.get("name") and not clean.get("customer_name"):
        clean["customer_name"] = clean["name"]

    if clean.get("favorite_category"):
        clean.setdefault("category", clean["favorite_category"])
        clean.setdefault("product_category", clean["favorite_category"])
    elif clean.get("category"):
        clean["favorite_category"] = clean["category"]

    rendered = str(template)

    # Step 1: Resolve optional conditional blocks {{#if var}}...{{/if}}
    def _cond_repl(match: re.Match) -> str:
        var_name = match.group(1).strip()
        body = match.group(2)
        return body if clean.get(var_name) else ""

    rendered = re.sub(
        r"\{\{\s*#if\s+([a-zA-Z0-9_]+)\s*\}\}(.*?)\{\{\s*/if\s*\}\}",
        _cond_repl,
        rendered,
        flags=re.DOTALL,
    )

    # Step 2: Resolve {{var}} and {{var | fallback}}
    def _var_repl(match: re.Match) -> str:
        key = match.group(1).strip()
        fallback = (match.group(2) or "").strip()
        val = clean.get(key, "")
        if val:
            return val
        if fallback:
            return fallback
        if key in clean:
            return ""
        # Leave genuinely unrecognized placeholder tokens untouched for validator warnings
        return match.group(0)

    rendered = re.sub(
        r"\{\{\s*([a-zA-Z0-9_]+)(?:\s*\|\s*([^}]+?))?\s*\}\}",
        _var_repl,
        rendered,
    )

    # Step 3: Clean excess blank lines caused by stripped optional blocks
    rendered = re.sub(r"[ \t]+\n", "\n", rendered)
    rendered = re.sub(r"\n{3,}", "\n\n", rendered)
    return rendered.strip()


def prepare_message(template: str, customer_data: Dict[str, Any]) -> str:
    """Backward-compatible alias for hydrate_template."""
    return hydrate_template(template, customer_data)
