import sqlite3
import csv
import io

from pathlib import Path
from typing import Any

from fastapi import FastAPI, HTTPException, Query,File, UploadFile
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field, field_validator

BASE_DIR = Path(__file__).resolve().parent
DB_PATH = BASE_DIR / "inventory.db"
STATIC_DIR = BASE_DIR / "static"
STATIC_DIR.mkdir(exist_ok=True)

app = FastAPI(title="局域网物品库存管理 API", version="1.0.0")


def get_conn() -> sqlite3.Connection:
    conn = sqlite3.connect(DB_PATH, timeout=15.0)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL;")
    conn.execute("PRAGMA synchronous=NORMAL;")
    return conn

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



def init_db() -> None:
    with get_conn() as conn:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS inventory (
                product_no TEXT PRIMARY KEY NOT NULL,
                ctf TEXT,
                sku TEXT,
                qty INTEGER,
                upc TEXT,
                description TEXT,
                area_code TEXT,
                updated_at TEXT NOT NULL DEFAULT (datetime('now', 'localtime'))
            );
            """
        )
        conn.execute("CREATE INDEX IF NOT EXISTS idx_inventory_area_code ON inventory(area_code);")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_inventory_sku ON inventory(sku);")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_inventory_upc ON inventory(upc);")


@app.on_event("startup")
def on_startup() -> None:
    init_db()


def _clean_str(v: Any) -> str | None:
    if v is None:
        return None
    s = str(v).strip()
    return s if s != "" else None


class ItemCreate(BaseModel):
    product_no: str = Field(..., min_length=1, max_length=128)
    ctf: str | None = None
    sku: str | None = None
    qty: int | None = None
    upc: str | None = None
    description: str | None = None
    area_code: str | None = None

    @field_validator("product_no")
    @classmethod
    def validate_product_no(cls, v: str) -> str:
        s = v.strip()
        if not s:
            raise ValueError("product_no 不能为空")
        return s

    @field_validator("ctf", "sku", "upc", "description", "area_code", mode="before")
    @classmethod
    def normalize_optional_str(cls, v: Any) -> str | None:
        return _clean_str(v)


class ItemUpdate(BaseModel):
    ctf: str | None = None
    sku: str | None = None
    qty: int | None = None
    upc: str | None = None
    description: str | None = None
    area_code: str | None = None

    @field_validator("ctf", "sku", "upc", "description", "area_code", mode="before")
    @classmethod
    def normalize_optional_str(cls, v: Any) -> str | None:
        return _clean_str(v)


def row_to_dict(row: sqlite3.Row) -> dict[str, Any]:
    return dict(row)

class BatchAreaCodeRequest(BaseModel):
    product_nos: list[str] = Field(..., min_length=1)
    area_code: str | None = None

    @field_validator("product_nos")
    @classmethod
    def clean_product_nos(cls, v: list[str]) -> list[str]:
        cleaned: list[str] = []
        seen: set[str] = set()
        for item in v:
            s = str(item).strip()
            if s and s not in seen:
                seen.add(s)
                cleaned.append(s)
        if not cleaned:
            raise ValueError("product_nos 至少需要一个有效单号")
        return cleaned

    @field_validator("area_code", mode="before")
    @classmethod
    def normalize_area_code(cls, v: Any) -> str | None:
        return _clean_str(v)

@app.get("/api/items/{product_no}")
def get_item(product_no: str) -> dict[str, Any]:
    with get_conn() as conn:
        row = conn.execute(
            """
            SELECT product_no, ctf, sku, qty, upc, description, area_code, updated_at
            FROM inventory
            WHERE product_no = ?
            """,
            (product_no,),
        ).fetchone()
    if not row:
        raise HTTPException(status_code=404, detail=f"未找到 product_no: {product_no}")
    return row_to_dict(row)

@app.post("/api/items/batch-area-code")
def batch_update_area_code(payload: BatchAreaCodeRequest) -> dict[str, Any]:
    """批量更新记录的 area_code。
    
    product_no长度 <= 10 时按 product_no 更新；
    product_no长度 > 10 时按 upc 更新。
    """

    nos = payload.product_nos
    target_area = payload.area_code
    chunk_size = 900

    # 按规则拆分
    product_nos = [n for n in nos if len(n) <= 10]
    upcs = [n for n in nos if len(n) > 10]

    matched_product_nos: list[str] = []
    matched_upcs: list[str] = []
    updated_count = 0

    with get_conn() as conn:

        # =========================
        # 按 product_no 处理
        # =========================
        if product_nos:
            for i in range(0, len(product_nos), chunk_size):
                chunk = product_nos[i:i + chunk_size]
                placeholders = ",".join("?" for _ in chunk)

                found_rows = conn.execute(
                    f"""
                    SELECT product_no
                    FROM inventory
                    WHERE product_no IN ({placeholders})
                    """,
                    chunk,
                ).fetchall()

                matched_product_nos.extend(
                    r["product_no"] for r in found_rows
                )

                cur = conn.execute(
                    f"""
                    UPDATE inventory
                    SET area_code = ?,
                        updated_at = datetime('now', 'localtime')
                    WHERE product_no IN ({placeholders})
                    """,
                    [target_area, *chunk],
                )

                if cur.rowcount > 0:
                    updated_count += cur.rowcount

        # =========================
        # 按 UPC 处理
        # =========================
        if upcs:
            for i in range(0, len(upcs), chunk_size):
                chunk = upcs[i:i + chunk_size]
                placeholders = ",".join("?" for _ in chunk)

                found_rows = conn.execute(
                    f"""
                    SELECT upc
                    FROM inventory
                    WHERE upc IN ({placeholders})
                    """,
                    chunk,
                ).fetchall()

                matched_upcs.extend(
                    r["upc"] for r in found_rows
                )

                cur = conn.execute(
                    f"""
                    UPDATE inventory
                    SET area_code = ?,
                        updated_at = datetime('now', 'localtime')
                    WHERE upc IN ({placeholders})
                    """,
                    [target_area, *chunk],
                )

                if cur.rowcount > 0:
                    updated_count += cur.rowcount

        conn.commit()

    matched_set = set(matched_product_nos) | set(matched_upcs)

    missing_nos = [
        n for n in nos
        if n not in matched_set
    ]

    return {
        "area_code": target_area,
        "requested_count": len(nos),
        "matched_count": len(matched_set),
        "updated_count": updated_count,
        "missing_product_nos": missing_nos,
    }


# @app.post("/api/items/batch-area-code")
# def batch_update_area_code(payload: BatchAreaCodeRequest) -> dict[str, Any]:
#     """批量更新多条 product_no 记录的 area_code 为同一个值（传 null 或空字符串则置为 NULL）。"""
#     nos = payload.product_nos
#     target_area = payload.area_code
#     chunk_size = 900  # 规避 SQLite 单次查询绑定参数上限（默认 999）

#     matched_nos: list[str] = []
#     updated_count = 0

#     with get_conn() as conn:
#         for i in range(0, len(nos), chunk_size):
#             chunk = nos[i : i + chunk_size]
#             placeholders = ",".join("?" for _ in chunk)

#             found_rows = conn.execute(
#                 f"SELECT product_no FROM inventory WHERE product_no IN ({placeholders})",
#                 chunk,
#             ).fetchall()
#             matched_nos.extend(r["product_no"] for r in found_rows)

#             cur = conn.execute(
#                 f"""
#                 UPDATE inventory
#                 SET area_code = ?,
#                     updated_at = datetime('now', 'localtime')
#                 WHERE product_no IN ({placeholders})
#                 """,
#                 [target_area, *chunk],
#             )
#             updated_count += cur.rowcount

#     matched_set = set(matched_nos)
#     missing_nos = [n for n in nos if n not in matched_set]

#     return {
#         "area_code": target_area,
#         "requested_count": len(nos),
#         "matched_count": len(matched_nos),
#         "updated_count": updated_count,
#         "missing_product_nos": missing_nos,
#     }




@app.get("/api/items")
def list_items(
    product_no: str | None = Query(default=None),
    sku: str | None = Query(default=None),
    upc: str | None = Query(default=None),
    area_code: str | None = Query(default=None),
    keyword: str | None = Query(default=None),
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=20, ge=1, le=500),
) -> dict[str, Any]:
    conditions: list[str] = []
    params: list[Any] = []

    if product_no and product_no.strip():
        conditions.append("product_no LIKE ?")
        params.append(f"%{product_no.strip()}%")
    if sku and sku.strip():
        conditions.append("sku LIKE ?")
        params.append(f"%{sku.strip()}%")
    if upc and upc.strip():
        conditions.append("upc LIKE ?")
        params.append(f"%{upc.strip()}%")
    if area_code is not None and area_code.strip() != "":
        if area_code.strip() == "__EMPTY__":
            conditions.append("(area_code IS NULL OR area_code = '')")
        else:
            conditions.append("area_code LIKE ?")
            params.append(f"%{area_code.strip()}%")
    if keyword and keyword.strip():
        kw = f"%{keyword.strip()}%"
        conditions.append(
            "(product_no LIKE ? OR ctf LIKE ? OR sku LIKE ? OR upc LIKE ? OR description LIKE ? OR area_code LIKE ?)"
        )
        params.extend([kw, kw, kw, kw, kw, kw])

    where_sql = f"WHERE {' AND '.join(conditions)}" if conditions else ""
    offset = (page - 1) * page_size

    with get_conn() as conn:
        total = conn.execute(f"SELECT COUNT(*) FROM inventory {where_sql}", params).fetchone()[0]
        rows = conn.execute(
            f"""
            SELECT product_no, ctf, sku, qty, upc, description, area_code, updated_at
            FROM inventory
            {where_sql}
            ORDER BY updated_at DESC, product_no ASC
            LIMIT ? OFFSET ?
            """,
            [*params, page_size, offset],
        ).fetchall()

    return {
        "total": total,
        "page": page,
        "page_size": page_size,
        "items": [row_to_dict(r) for r in rows],
    }





@app.post("/api/items", status_code=201)
def create_item(payload: ItemCreate) -> dict[str, Any]:
    try:
        with get_conn() as conn:
            conn.execute(
                """
                INSERT INTO inventory (
                    product_no, ctf, sku, qty, upc, description, area_code, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, datetime('now', 'localtime'))
                """,
                (
                    payload.product_no,
                    payload.ctf,
                    payload.sku,
                    payload.qty,
                    payload.upc,
                    payload.description,
                    payload.area_code,
                ),
            )
            row = conn.execute(
                """
                SELECT product_no, ctf, sku, qty, upc, description, area_code, updated_at
                FROM inventory
                WHERE product_no = ?
                """,
                (payload.product_no,),
            ).fetchone()
    except sqlite3.IntegrityError:
        raise HTTPException(status_code=409, detail=f"product_no 已存在: {payload.product_no}")
    return row_to_dict(row)


@app.put("/api/items/{product_no}")
def update_item(product_no: str, payload: ItemUpdate) -> dict[str, Any]:
    with get_conn() as conn:
        existing = conn.execute(
            "SELECT product_no FROM inventory WHERE product_no = ?",
            (product_no,),
        ).fetchone()
        if not existing:
            raise HTTPException(status_code=404, detail=f"未找到 product_no: {product_no}")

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
                payload.ctf,
                payload.sku,
                payload.qty,
                payload.upc,
                payload.description,
                payload.area_code,
                product_no,
            ),
        )
        row = conn.execute(
            """
            SELECT product_no, ctf, sku, qty, upc, description, area_code, updated_at
            FROM inventory
            WHERE product_no = ?
            """,
            (product_no,),
        ).fetchone()
    return row_to_dict(row)


@app.delete("/api/items/{product_no}")
def delete_item(product_no: str) -> dict[str, Any]:
    with get_conn() as conn:
        cur = conn.execute("DELETE FROM inventory WHERE product_no = ?", (product_no,))
        if cur.rowcount == 0:
            raise HTTPException(status_code=404, detail=f"未找到 product_no: {product_no}")
    return {"deleted": True, "product_no": product_no}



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



app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")


@app.get("/")
def serve_index() -> FileResponse:
    return FileResponse(STATIC_DIR / "index.html")


if __name__ == "__main__":
    import uvicorn

    uvicorn.run("main:app", host="0.0.0.0", port=9020, reload=False)
