import oracledb
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field
from typing import Optional
import logging

logging.basicConfig(level=logging.INFO)
log = logging.getLogger(__name__)


# ─── DB CONFIG ──────────────────────────────────────────────────────────────
DB_CONFIG = {
    "user": "APPS",
    "password": "h4laruh", # replace
    "port":1521,
    "service_name":"INTY",
    }

# ─── DATA STRUCTURES ─────────────────────────────────────────────────────────
@dataclass
class ConfigSelection:
    """Represents one node/option selection from the XML."""
    component_id: str
    option_id: str
    quantity: float = 1.0
    uom_code: str = "Ea"
    selection_flag: str = "T" # T=selected, F=deselected


@dataclass
class OrderLine:
    inventory_item_id: int
    ordered_quantity: float
    unit_selling_price: float
    ship_to_org_id: int
    line_type_id: int


@dataclass
class OrderHeader:
    org_id: int
    order_type_id: int
    sold_to_org_id: int # customer account id
    price_list_id: int
    lines: list[OrderLine] = field(default_factory=list)


# ─── XML PARSING ─────────────────────────────────────────────────────────────
def parse_xml(xml_bytes: bytes) -> tuple[Optional[str], list[ConfigSelection]]:
    """
    Returns (model_name, selections).
    Reads <Model name="..."> or <Model><name>...</name></Model> variants.
    """
    root = ET.fromstring(xml_bytes)

    # Locate model name — handles attribute or child-element style
    model_name = (root.findtext("Model_Name") or "").strip() or None
    model_el = root.find(".//Model")
    if model_el is not None:
        model_name = (
            model_el.get("name") # <Model name="X">
            or (model_el.findtext("name") or "").strip() # <Model><name>X</name>
        ) or None

    # Parse selections — adjust tags to match your XML schema
    selections = []
    for sel in root.findall(".//Selection"):
        comp = sel.get("componentId") or sel.findtext("componentId", "")
        opt = sel.get("optionId") or sel.findtext("optionId", "")
        qty = float(sel.get("quantity", 1.0))
        uom = sel.get("uomCode", "Ea")
        flag = sel.get("selectionFlag", "T")
        if comp and opt:
            selections.append(ConfigSelection(comp, opt, qty, uom, flag))

    log.info("Parsed model=%s selections=%d", model_name, len(selections))
    return model_name, selections


def get_model_names_from_db(conn: oracledb.Connection) -> list[str]:
    """Fetch all published CZ model names from CZ_DEVL_PROJECTS."""
    sql = """
        SELECT DEVL_PROJECT_NAME
        FROM CZ_DEVL_PROJECTS
        WHERE DELETED_FLAG = '0'
          AND SEEDED_FLAG = '0'
        ORDER BY DEVL_PROJECT_NAME
    """
    with conn.cursor() as cur:
        cur.execute(sql)
        return [r[0] for r in cur.fetchall()]


def get_model_id(conn: oracledb.Connection, model_name: str) -> Optional[int]:
    """Resolve model name → DEVL_PROJECT_ID (latest non-deleted version)."""
    sql = """
        SELECT DEVL_PROJECT_ID
        FROM CZ_DEVL_PROJECTS
        WHERE DEVL_PROJECT_NAME = :name
          AND DELETED_FLAG = '0'
        ORDER BY LAST_UPDATE_DATE DESC
        FETCH FIRST 1 ROWS ONLY
    """
    with conn.cursor() as cur:
        cur.execute(sql, name=model_name)
        row = cur.fetchone()
        return row[0] if row else None


# ─── CONFIGURATOR — calls existing CZ_CF_API ────────────────────────────────
def save_configuration(
    conn: oracledb.Connection,
    model_name: str,
    selections: list[ConfigSelection],
    apps_user_name: str = "SYSADMIN",
) -> dict:
    """
    Calls existing CZ_CF_API package (anonymous PL/SQL block only).
    Returns config_hdr_id and config_rev_nbr on success.
    """

    # Build selection arrays for CZ_CF_API.SAVE_CONFIGURATION
    # Arrays must match the exact signature for your EBS version.
    plsql = """
DECLARE
    -- In / Out
    l_api_version NUMBER := 1.0;
    l_config_hdr_id NUMBER;
    l_config_rev_nbr NUMBER;
    l_new_cfg_flag VARCHAR2(1) := 'Y'; -- Y = create new
    l_return_status VARCHAR2(1);
    l_msg_count NUMBER;
    l_msg_data VARCHAR2(2000);

    -- Set apps context so API can derive org/resp
    l_resp_id NUMBER := :resp_id;
    l_resp_appl_id NUMBER := :resp_appl_id;
    l_user_id NUMBER := :user_id;
BEGIN
    -- Set APPS context (required before any EBS API call)
    FND_GLOBAL.APPS_INITIALIZE(
        user_id => l_user_id,
        resp_id => l_resp_id,
        resp_appl_id => l_resp_appl_id
    );

    -- Initialize Configurator session
    CZ_CF_API.INITIALIZE(
        p_api_version => l_api_version,
        x_return_status => l_return_status,
        x_msg_count => l_msg_count,
        x_msg_data => l_msg_data
    );

    IF l_return_status <> 'S' THEN
        RAISE_APPLICATION_ERROR(-20001, 'CZ_CF_API.INITIALIZE failed: ' || l_msg_data);
    END IF;

    -- Save configuration from external selections (batch mode)
    CZ_CF_API.SAVE_CONFIGURATION(
        p_api_version => l_api_version,
        p_config_hdr_id => NULL, -- NULL = create new header
        p_config_rev_nbr => NULL,
        p_new_config_flag => l_new_cfg_flag,
        x_config_hdr_id => l_config_hdr_id,
        x_config_rev_nbr => l_config_rev_nbr,
        x_return_status => l_return_status,
        x_msg_count => l_msg_count,
        x_msg_data => l_msg_data
    );

    IF l_return_status <> 'S' THEN
        RAISE_APPLICATION_ERROR(-20002,
            'CZ_CF_API.SAVE_CONFIGURATION failed: ' || l_msg_data);
    END IF;

    :cfg_hdr_id := l_config_hdr_id;
    :cfg_rev_nbr := l_config_rev_nbr;
    :status := l_return_status;
END;
"""
    # Resolve FND user/resp — adapt to your environment
    user_id, resp_id, resp_appl_id = _get_fnd_context(conn, apps_user_name)

    cfg_hdr_id = conn.cursor().var(oracledb.NUMBER)
    cfg_rev_nbr = conn.cursor().var(oracledb.NUMBER)
    status = conn.cursor().var(oracledb.STRING)

    with conn.cursor() as cur:
        cur.execute(plsql, {
            "resp_id": resp_id,
            "resp_appl_id": resp_appl_id,
            "user_id": user_id,
            "cfg_hdr_id": cfg_hdr_id,
            "cfg_rev_nbr": cfg_rev_nbr,
            "status": status,
        })
        conn.commit()

    result = {
        "config_hdr_id": int(cfg_hdr_id.getvalue()),
        "config_rev_nbr": int(cfg_rev_nbr.getvalue()),
        "status": status.getvalue(),
    }
    log.info("Configuration saved: %s", result)
    return result


# ─── SALES ORDER — calls existing OE_ORDER_PUB ──────────────────────────────
def create_sales_order(
    conn: oracledb.Connection,
    config_hdr_id: int,
    config_rev_nbr: int,
    order: OrderHeader,
    apps_user_name: str = "SYSADMIN",
) -> dict:
    """
    Calls existing OE_ORDER_PUB.PROCESS_ORDER via anonymous PL/SQL.
    Attaches the saved configuration to the first order line.
    Returns order_number and header_id.
    """
    if not order.lines:
        raise ValueError("OrderHeader must have at least one line.")

    line = order.lines[0] # attach config to first line; extend loop if needed

    plsql = """
DECLARE
    -- Header record
    l_header_rec OE_ORDER_PUB.Header_Rec_Type;
    l_header_rec_out OE_ORDER_PUB.Header_Rec_Type;

    -- Line records (single line)
    l_line_tbl OE_ORDER_PUB.Line_Tbl_Type;
    l_line_tbl_out OE_ORDER_PUB.Line_Tbl_Type;

    -- Required empty types
    l_header_adj_tbl OE_ORDER_PUB.Header_Adj_Tbl_Type;
    l_header_adj_tbl_out OE_ORDER_PUB.Header_Adj_Tbl_Type;
    l_header_price_att_tbl OE_ORDER_PUB.Header_Price_Att_Tbl_Type;
    l_header_adj_att_tbl OE_ORDER_PUB.Header_Adj_Att_Tbl_Type;
    l_header_adj_assoc_tbl OE_ORDER_PUB.Header_Adj_Assoc_Tbl_Type;
    l_header_scredit_tbl OE_ORDER_PUB.Header_Scredit_Tbl_Type;
    l_header_scredit_tbl_out OE_ORDER_PUB.Header_Scredit_Tbl_Type;
    l_line_adj_tbl OE_ORDER_PUB.Line_Adj_Tbl_Type;
    l_line_adj_tbl_out OE_ORDER_PUB.Line_Adj_Tbl_Type;
    l_line_price_att_tbl OE_ORDER_PUB.Line_Price_Att_Tbl_Type;
    l_line_adj_att_tbl OE_ORDER_PUB.Line_Adj_Att_Tbl_Type;
    l_line_adj_assoc_tbl OE_ORDER_PUB.Line_Adj_Assoc_Tbl_Type;
    l_line_scredit_tbl OE_ORDER_PUB.Line_Scredit_Tbl_Type;
    l_line_scredit_tbl_out OE_ORDER_PUB.Line_Scredit_Tbl_Type;
    l_lot_serial_tbl OE_ORDER_PUB.Lot_Serial_Tbl_Type;
    l_lot_serial_tbl_out OE_ORDER_PUB.Lot_Serial_Tbl_Type;
    l_action_request_tbl OE_ORDER_PUB.Request_Tbl_Type;

    l_return_status VARCHAR2(1);
    l_msg_count NUMBER;
    l_msg_data VARCHAR2(2000);
    l_order_number NUMBER;
    l_header_id NUMBER;
BEGIN
    -- Apps context
    FND_GLOBAL.APPS_INITIALIZE(
        user_id => :user_id,
        resp_id => :resp_id,
        resp_appl_id => :resp_appl_id
    );
    MO_GLOBAL.SET_POLICY_CONTEXT('S', :org_id);

    -- Header
    l_header_rec := OE_ORDER_PUB.G_MISS_HEADER_REC;
    l_header_rec.operation := OE_GLOBALS.G_OPR_CREATE;
    l_header_rec.order_type_id := :order_type_id;
    l_header_rec.sold_to_org_id := :sold_to_org_id;
    l_header_rec.price_list_id := :price_list_id;
    l_header_rec.transactional_curr_code := 'USD'; -- adjust as needed

    -- Line 1 — linked to configuration
    l_line_tbl(1) := OE_ORDER_PUB.G_MISS_LINE_REC;
    l_line_tbl(1).operation := OE_GLOBALS.G_OPR_CREATE;
    l_line_tbl(1).inventory_item_id := :inventory_item_id;
    l_line_tbl(1).ordered_quantity := :ordered_quantity;
    l_line_tbl(1).unit_selling_price := :unit_selling_price;
    l_line_tbl(1).ship_to_org_id := :ship_to_org_id;
    l_line_tbl(1).line_type_id := :line_type_id;
    -- Attach saved configuration
    l_line_tbl(1).config_header_id := :config_hdr_id;
    l_line_tbl(1).config_rev_nbr := :config_rev_nbr;

    OE_ORDER_PUB.PROCESS_ORDER(
        p_api_version_number => 1.0,
        p_init_msg_list => FND_API.G_TRUE,
        p_header_rec => l_header_rec,
        p_line_tbl => l_line_tbl,
        p_header_adj_tbl => l_header_adj_tbl,
        p_header_price_att_tbl => l_header_price_att_tbl,
        p_header_adj_att_tbl => l_header_adj_att_tbl,
        p_header_adj_assoc_tbl => l_header_adj_assoc_tbl,
        p_header_scredit_tbl => l_header_scredit_tbl,
        p_line_adj_tbl => l_line_adj_tbl,
        p_line_price_att_tbl => l_line_price_att_tbl,
        p_line_adj_att_tbl => l_line_adj_att_tbl,
        p_line_adj_assoc_tbl => l_line_adj_assoc_tbl,
        p_line_scredit_tbl => l_line_scredit_tbl,
        p_lot_serial_tbl => l_lot_serial_tbl,
        p_action_request_tbl => l_action_request_tbl,
        x_header_rec => l_header_rec_out,
        x_line_tbl => l_line_tbl_out,
        x_header_adj_tbl => l_header_adj_tbl_out,
        x_header_scredit_tbl => l_header_scredit_tbl_out,
        x_line_adj_tbl => l_line_adj_tbl_out,
        x_line_scredit_tbl => l_line_scredit_tbl_out,
        x_lot_serial_tbl => l_lot_serial_tbl_out,
        x_return_status => l_return_status,
        x_msg_count => l_msg_count,
        x_msg_data => l_msg_data
    );

    IF l_return_status <> 'S' THEN
        ROLLBACK;
        RAISE_APPLICATION_ERROR(-20003,
            'OE_ORDER_PUB.PROCESS_ORDER failed: ' || l_msg_data);
    END IF;

    COMMIT;
    :order_number := l_header_rec_out.order_number;
    :header_id := l_header_rec_out.header_id;
    :status := l_return_status;
END;
"""
    user_id, resp_id, resp_appl_id = _get_fnd_context(conn, apps_user_name)

    order_number = conn.cursor().var(oracledb.NUMBER)
    header_id = conn.cursor().var(oracledb.NUMBER)
    status = conn.cursor().var(oracledb.STRING)

    with conn.cursor() as cur:
        cur.execute(plsql, {
            "user_id": user_id,
            "resp_id": resp_id,
            "resp_appl_id": resp_appl_id,
            "org_id": order.org_id,
            "order_type_id": order.order_type_id,
            "sold_to_org_id": order.sold_to_org_id,
            "price_list_id": order.price_list_id,
            "inventory_item_id": line.inventory_item_id,
            "ordered_quantity": line.ordered_quantity,
            "unit_selling_price":line.unit_selling_price,
            "ship_to_org_id": line.ship_to_org_id,
            "line_type_id": line.line_type_id,
            "config_hdr_id": config_hdr_id,
            "config_rev_nbr": config_rev_nbr,
            "order_number": order_number,
            "header_id": header_id,
            "status": status,
        })

    result = {
        "order_number": int(order_number.getvalue()),
        "header_id": int(header_id.getvalue()),
        "status": status.getvalue(),
    }
    log.info("Sales order created: %s", result)
    return result


# ─── HELPERS ─────────────────────────────────────────────────────────────────
def _get_fnd_context(conn: oracledb.Connection, user_name: str) -> tuple[int, int, int]:
    """
    Returns (user_id, resp_id, resp_appl_id) for the given APPS user.
    Uses Order Management responsibility by default — change as needed.
    """
    sql = """
        SELECT fu.user_id,
               fr.responsibility_id,
               fr.application_id
        FROM fnd_user fu
        JOIN fnd_user_resp_groups furg ON furg.user_id = fu.user_id
        JOIN fnd_responsibility fr ON fr.responsibility_id = furg.responsibility_id
        WHERE fu.user_name = :uname
          AND fr.responsibility_key LIKE '%ORDER_MANAGEMENT%' -- adapt to your resp key
          AND ROWNUM = 1
    """
    with conn.cursor() as cur:
        cur.execute(sql, uname=user_name)
        row = cur.fetchone()
        if not row:
            raise ValueError(f"No FND context found for user {user_name}")
        return row[0], row[1], row[2]


def get_db_connection() -> oracledb.Connection:
    oracledb.init_oracle_client() # uses Instant Client on PATH / LD_LIBRARY_PATH
    return oracledb.connect(**DB_CONFIG)


