def decode_csv_bytes(raw_bytes: bytes) -> str:
    # 优先尝试 utf-8-sig（兼容带 BOM 的 UTF-8），再尝试 gbk/cp936（兼容中文 Excel 导出），最后 latin-1 保底
    for encoding in ("utf-8-sig", "utf-8", "gb18030", "cp936"):
        try:
            return raw_bytes.decode(encoding)
        except UnicodeDecodeError:
            continue
    raise HTTPException(status_code=400, detail="无法识别 CSV 文件编码，请另存为 UTF-8 或 GBK 编码")


def parse_optional_int(raw_val: str | None, row_num: int) -> int | None:
    s = _clean_str(raw_val)
    if s is None:
        return None
    try:
        # 兼容部分表格导出成 "10.0" 的情况，若非纯整数则报错
        if "." in s:
            raise ValueError("qty 必须为整数")
        return int(s)
    except ValueError:
        raise ValueError(f"第 {row_num} 行 qty 无效（'{s}'），必须为整数或留空")



@app.post("/api/items/import-csv")
async def import_csv(
    file: UploadFile = File(...),
    mode: str = Query(default="upsert", pattern="^(insert|upsert)$"),
) -> dict[str, Any]:
    if not file.filename or not file.filename.lower().endswith(".csv"):
        raise HTTPException(status_code=400, detail="请上传 .csv 格式文件")

    raw_bytes = await file.read()
    if not raw_bytes:
        raise HTTPException(status_code=400, detail="上传的 CSV 文件为空")

    text = decode_csv_bytes(raw_bytes)
    reader = csv.DictReader(io.StringIO(text))

    if not reader.fieldnames:
        raise HTTPException(status_code=400, detail="CSV 缺少表头行")

    # 统一转小写并去空格，兼容表头大小写或多余空格
    field_map = {name.strip().lower(): name for name in reader.fieldnames if name}
    if "product_no" not in field_map:
        raise HTTPException(status_code=400, detail="CSV 表头必须包含 product_no 列")

    allowed_cols = ["product_no", "ctf", "sku", "qty", "upc", "description", "area_code"]
    inserted_count = 0
    updated_count = 0
    skipped_count = 0
    errors: list[dict[str, Any]] = []

    with get_conn() as conn:
        for idx, row in enumerate(reader, start=2):  # 第 1 行为表头，数据从第 2 行开始
            # 跳过完全空行
            if not any((v or "").strip() for v in row.values() if v is not None):
                continue

            raw_pno = row.get(field_map["product_no"])
            product_no = _clean_str(raw_pno)
            if not product_no:
                errors.append({"row": idx, "product_no": raw_pno, "reason": "product_no 不能为空"})
                continue

            try:
                qty_val = parse_optional_int(
                    row.get(field_map["qty"]) if "qty" in field_map else None,
                    idx,
                )
            except ValueError as exc:
                errors.append({"row": idx, "product_no": product_no, "reason": str(exc)})
                continue

            record = {
                "product_no": product_no,
                "ctf": _clean_str(row.get(field_map["ctf"])) if "ctf" in field_map else None,
                "sku": _clean_str(row.get(field_map["sku"])) if "sku" in field_map else None,
                "qty": qty_val,
                "upc": _clean_str(row.get(field_map["upc"])) if "upc" in field_map else None,
                "description": (
                    _clean_str(row.get(field_map["description"])) if "description" in field_map else None
                ),
                "area_code": (
                    _clean_str(row.get(field_map["area_code"])) if "area_code" in field_map else None
                ),
            }

            existed = conn.execute(
                "SELECT 1 FROM inventory WHERE product_no = ?",
                (product_no,),
            ).fetchone()

            if existed:
                if mode == "insert":
                    skipped_count += 1
                    continue
                conn.execute(
                    """
                    UPDATE inventory
                    SET ctf = ?,
                        sku = ?,
                        qty = ?,
                        upc = ?,
                        description = ?,
                        area_code = ?,
                        updated_at = datetime('now', 'localtime')
                    WHERE product_no = ?
                    """,
                    (
                        record["ctf"],
                        record["sku"],
                        record["qty"],
                        record["upc"],
                        record["description"],
                        record["area_code"],
                        product_no,
                    ),
                )
                updated_count += 1
            else:
                conn.execute(
                    """
                    INSERT INTO inventory (
                        product_no, ctf, sku, qty, upc, description, area_code, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, datetime('now', 'localtime'))
                    """,
                    (
                        record["product_no"],
                        record["ctf"],
                        record["sku"],
                        record["qty"],
                        record["upc"],
                        record["description"],
                        record["area_code"],
                    ),
                )
                inserted_count += 1

    return {
        "mode": mode,
        "inserted_count": inserted_count,
        "updated_count": updated_count,
        "skipped_count": skipped_count,
        "error_count": len(errors),
        "errors": errors[:50],  # 最多返回前 50 条行级错误，避免响应过大
    }

