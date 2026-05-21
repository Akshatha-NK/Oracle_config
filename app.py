import streamlit as st
import oracledb
from oracle_config import (
    parse_xml,
    get_model_names_from_db,
    get_model_id,
    save_configuration,
    create_sales_order,
    get_db_connection,
    OrderHeader,
    OrderLine,
)

# ─── HARD-CODED ORDER DEFAULTS — replace with your values or make them inputs ─
ORDER_DEFAULTS = {
    "org_id": 204, # Operating unit
    "order_type_id": 1437, # Order transaction type
    "sold_to_org_id": 1006, # Customer account
    "price_list_id": 1000, # Price list
    "inventory_item_id": 149, # Model item on the SO line
    "ordered_quantity": 1.0,
    "unit_selling_price": 0.0, # 0 = derive from price list
    "ship_to_org_id": 204,
    "line_type_id": 1438,
}
APPS_USER = "SYSADMIN" # EBS user for FND context


# ─── UI ───────────────────────────────────────────────────────────────────────
st.set_page_config(page_title="Oracle Configurator → Sales Order", layout="centered")
st.title("Oracle Configurator → Sales Order")

# Step 1: XML upload
uploaded = st.file_uploader("Upload configuration XML", type=["xml"])

model_name_from_xml = None
selections = []

if uploaded:
    xml_bytes = uploaded.read()
    try:
        model_name_from_xml, selections = parse_xml(xml_bytes)
    except Exception as e:
        st.error(f"XML parse error: {e}")
        st.stop()

    if selections:
        st.success(f"Parsed {len(selections)} selection(s) from XML.")
    else:
        st.warning("No <Selection> elements found in XML — configuration will be empty.")

# Step 2: Model name — from XML or dropdown
st.subheader("Model Name")

col1, col2 = st.columns([3, 1])
with col1:
    if model_name_from_xml:
        st.info(f"Model name read from XML: **{model_name_from_xml}**")
        use_xml_name = st.checkbox("Override with dropdown selection", value=False)
    else:
        use_xml_name = False

if not model_name_from_xml or not use_xml_name is False or (model_name_from_xml and not use_xml_name):
    # Decide whether to show dropdown
    show_dropdown = (not model_name_from_xml) or use_xml_name

    if show_dropdown:
        with st.spinner("Loading model list from Oracle..."):
            try:
                conn = get_db_connection()
                db_models = get_model_names_from_db(conn)
                conn.close()
            except Exception as e:
                st.error(f"DB connection failed: {e}")
                st.stop()

        if not db_models:
            st.error("No published models found in CZ_DEVL_PROJECTS.")
            st.stop()

        chosen_model = st.selectbox("Select Model", options=db_models)
    else:
        chosen_model = model_name_from_xml
else:
    chosen_model = model_name_from_xml

# Step 3: Submit
st.divider()
if st.button("Save Configuration & Create Sales Order", type="primary", disabled=not uploaded):
    if not chosen_model:
        st.error("Model name is required.")
        st.stop()

    with st.spinner("Connecting to Oracle EBS..."):
        try:
            conn = get_db_connection()
        except Exception as e:
            st.error(f"DB connection failed: {e}")
            st.stop()

    # Resolve model ID
    model_id = get_model_id(conn, chosen_model)
    if not model_id:
        st.error(f"Model '{chosen_model}' not found in CZ_DEVL_PROJECTS.")
        conn.close()
        st.stop()

    # Save configuration (calls existing CZ_CF_API)
    with st.spinner("Saving configuration via CZ_CF_API..."):
        try:
            cfg_result = save_configuration(
                conn = conn,
                model_name = chosen_model,
                selections = selections,
                apps_user_name = APPS_USER,
            )
        except Exception as e:
            st.error(f"Configuration save failed: {e}")
            conn.close()
            st.stop()

    st.success(
        f"Configuration saved — "
        f"HDR: {cfg_result['config_hdr_id']} "
        f"REV: {cfg_result['config_rev_nbr']}"
    )

    # Create sales order (calls existing OE_ORDER_PUB.PROCESS_ORDER)
    order = OrderHeader(
        org_id = ORDER_DEFAULTS["org_id"],
        order_type_id = ORDER_DEFAULTS["order_type_id"],
        sold_to_org_id = ORDER_DEFAULTS["sold_to_org_id"],
        price_list_id = ORDER_DEFAULTS["price_list_id"],
        lines = [OrderLine(
            inventory_item_id = ORDER_DEFAULTS["inventory_item_id"],
            ordered_quantity = ORDER_DEFAULTS["ordered_quantity"],
            unit_selling_price = ORDER_DEFAULTS["unit_selling_price"],
            ship_to_org_id = ORDER_DEFAULTS["ship_to_org_id"],
            line_type_id = ORDER_DEFAULTS["line_type_id"],
        )],
    )

    with st.spinner("Creating Sales Order via OE_ORDER_PUB..."):
        try:
            so_result = create_sales_order(
                conn = conn,
                config_hdr_id = cfg_result["config_hdr_id"],
                config_rev_nbr = cfg_result["config_rev_nbr"],
                order = order,
                apps_user_name = APPS_USER,
            )
        except Exception as e:
            st.error(f"Sales order creation failed: {e}")
            conn.close()
            st.stop()

    conn.close()

    # ── Result display ────────────────────────────────────────────────────────
    st.divider()
    st.subheader("✅ Sales Order Created")
    col_a, col_b = st.columns(2)
    col_a.metric("Order Number", so_result["order_number"])
    col_b.metric("Header ID", so_result["header_id"])

    st.json({
        "model_name": chosen_model,
        "model_id": model_id,
        "config_hdr_id": cfg_result["config_hdr_id"],
        "config_rev_nbr": cfg_result["config_rev_nbr"],
        "order_number": so_result["order_number"],
        "header_id": so_result["header_id"],
    })
