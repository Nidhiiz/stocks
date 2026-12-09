import os

v14_path = r'e:\API_connect\trading\v14\backend\services\covered_call_service.py'
v15_path = r'e:\API_connect\trading\v15\backend\services\ce_pe_service.py'

with open(v14_path, 'r', encoding='utf-8') as f:
    lines = f.readlines()

def get_function(func_name, start_index=0):
    start = -1
    for i in range(start_index, len(lines)):
        if lines[i].startswith(f'def {func_name}(') or lines[i].startswith(f'    @staticmethod\n    def {func_name}('):
            start = i
            break
    if start == -1:
        return ""
    
    # find end of function
    end = start + 1
    indent_level = len(lines[start]) - len(lines[start].lstrip())
    while end < len(lines):
        if lines[end].strip() != '' and not lines[end].startswith(' ') and not lines[end].startswith('\t'):
            break
        end += 1
    return "".join(lines[start:end])

funcs = [
    "_get_user_ids_for_account",
    "_load_holdings_map",
    "_load_fno_positions_map",
    "_get_master_account_id",
    "get_master_reference_positions",
    "get_group_master_reference_positions"
]

code_to_add = "\n\n# --- Ported Master Reference Helpers ---\nfrom collections import defaultdict\n"
for func in funcs:
    code = get_function(func)
    if code:
        # Convert standalone functions to staticmethods if we put them inside the class, 
        # or leave them outside. In v14 they were mostly outside. 
        # Let's keep them outside for simplicity, or put them outside the class in v15.
        code_to_add += "\n" + code
    else:
        print(f"Could not find {func}")

# Append to v15
with open(v15_path, 'a', encoding='utf-8') as f:
    f.write(code_to_add)

print("Successfully ported functions.")
