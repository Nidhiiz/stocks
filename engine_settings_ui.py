import streamlit as st
import frontend.api_client as api_client

def render_engine_settings(user_id: int, engine_name: str, config: dict, expander_title: str = "⚙️ Configuration") -> tuple[dict, dict]:
    """
    Renders dynamic settings for a specific engine.
    
    config format:
    {
        "weights": [
            {"key": "profit", "label": "Profit Weight", "default": 25, "min": 0, "max": 100},
            ...
        ],
        "lookbacks": [
            {"key": "proximity_pct", "label": "Proximity to High %", "default": 5, "min": 0, "max": 20, "step": 1, "help": "..."},
            ...
        ]
    }
    """
    if not config.get("weights") and not config.get("lookbacks"):
        return {}, {}
        
    cache_key_settings = f"_{engine_name}_settings_{user_id}"
    cache_key_lookbacks = f"_{engine_name}_lookbacks_{user_id}"
    cache_key_expander = f"_{engine_name}_expander_{user_id}"
    
    if cache_key_expander not in st.session_state:
        st.session_state[cache_key_expander] = False
        
    if cache_key_settings not in st.session_state or cache_key_lookbacks not in st.session_state:
        try:
            settings_data = api_client.get_engine_settings(user_id, engine_name)
            # Use saved settings if available, else fallback to config defaults
            saved_weights = settings_data.get("weights", {})
            saved_lookbacks = settings_data.get("lookbacks", {})
            
            # Apply defaults if missing from saved state
            default_weights = {w["key"]: w.get("default", 25) for w in config.get("weights", [])}
            default_lookbacks = {l["key"]: l.get("default", 14) for l in config.get("lookbacks", [])}
            
            st.session_state[cache_key_settings] = {**default_weights, **saved_weights}
            st.session_state[cache_key_lookbacks] = {**default_lookbacks, **saved_lookbacks}
        except Exception:
            st.session_state[cache_key_settings] = {w["key"]: w.get("default", 25) for w in config.get("weights", [])}
            st.session_state[cache_key_lookbacks] = {l["key"]: l.get("default", 14) for l in config.get("lookbacks", [])}

    with st.expander(expander_title, expanded=st.session_state[cache_key_expander]):
        st.caption(f"Adjust settings for {engine_name.replace('_', ' ').title()}")
        
        current_weights = {}
        current_lookbacks = {}
        
        # Display weights
        if config.get("weights"):
            st.markdown("**Weights**")
            weight_cols = st.columns(len(config["weights"]) if len(config["weights"]) <= 4 else 4)
            for i, w_cfg in enumerate(config["weights"]):
                with weight_cols[i % 4]:
                    key = w_cfg["key"]
                    current_weights[key] = st.slider(
                        w_cfg["label"],
                        min_value=w_cfg.get("min", 0),
                        max_value=w_cfg.get("max", 100),
                        value=st.session_state[cache_key_settings].get(key, w_cfg.get("default", 25)),
                        step=w_cfg.get("step", 1),
                        help=w_cfg.get("help", None),
                        key=f"w_{engine_name}_{key}_{user_id}"
                    )
            
            if sum(current_weights.values()) == 0 and len(current_weights) > 0:
                st.warning("All weights are 0. Factors will be weighted equally.")

        # Display lookbacks
        if config.get("lookbacks"):
            st.markdown("**Parameters & Time Durations**")
            lookback_cols = st.columns(len(config["lookbacks"]) if len(config["lookbacks"]) <= 4 else 4)
            for i, l_cfg in enumerate(config["lookbacks"]):
                with lookback_cols[i % 4]:
                    key = l_cfg["key"]
                    current_lookbacks[key] = st.slider(
                        l_cfg["label"],
                        min_value=l_cfg.get("min", 1),
                        max_value=l_cfg.get("max", 100),
                        value=st.session_state[cache_key_lookbacks].get(key, l_cfg.get("default", 14)),
                        step=l_cfg.get("step", 1),
                        help=l_cfg.get("help", ""),
                        key=f"l_{engine_name}_{key}_{user_id}"
                    )
        
        weights_changed = current_weights != st.session_state[cache_key_settings]
        lookbacks_changed = current_lookbacks != st.session_state[cache_key_lookbacks]
        
        if weights_changed or lookbacks_changed:
            st.session_state[cache_key_settings] = current_weights
            st.session_state[cache_key_lookbacks] = current_lookbacks
            try:
                api_client.save_engine_settings(user_id, engine_name, current_weights, current_lookbacks)
            except Exception as e:
                st.toast(f"Failed to save {engine_name} settings: {e}")
                
            # Usually changing lookbacks requires a refetch
            if lookbacks_changed or weights_changed:
                st.rerun()
                
    return st.session_state[cache_key_settings], st.session_state[cache_key_lookbacks]
