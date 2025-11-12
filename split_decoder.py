import re
import csrapi as csr
import argparse
import os
from typing import List, Union

# --- Node class for hierarchy ---
class Node:
    def __init__(self, children: List[Union["Node", str]]):
        self.children = children
        self.name = None


# --- ABSDEF helper ---
def get_absdef(bus_root: str, bus_protocol: str):
    parts = bus_protocol.split("_")
    family = f"{parts[0]}{parts[1]}"   # e.g., AMBA3
    bus = parts[2]                      # e.g., APB

    bus_family_dir = os.path.join(bus_root, family, bus)
    versions = sorted(os.listdir(bus_family_dir))
    if not versions:
        raise RuntimeError(f"No version found in {bus_family_dir}")
    version = versions[0]

    rtl_folder = f"{bus}_rtl"  # simple generic: bus name + "_rtl"
    return [bus_root, family, rtl_folder, version]


# --- Hierarchical decoder generator ---
def generate_decoder_hierarchy(leaves, properties, decoders_max_output, pipeline_stages=None):
    """
    Generate hierarchical decoder structure.
    
    pipeline_stages: dict mapping parent->child to enable pipeline stages
                     e.g., {'L1a': ['L2b'], 'L2a': ['L3c'], 'TOP': ['L1a']}
                     or True to enable everywhere
                     Special key 'TOP' represents input to top-level decoder
    """
    if decoders_max_output < 2:
        print("Warning: decoders_max_output cannot be below 2. Setting it to 2")
        decoders_max_output = 2

    pipeline_everywhere = pipeline_stages is True
    pipeline_stages = pipeline_stages if isinstance(pipeline_stages, dict) else {}

    current_level = [leaf for leaf in leaves]
    blocks_by_level = []

    while len(current_level) > decoders_max_output:
        groups = [current_level[i:i+decoders_max_output] for i in range(0, len(current_level), decoders_max_output)]
        level_nodes = [Node(group) for group in groups]
        blocks_by_level.append(level_nodes)
        current_level = level_nodes

    # If we still have multiple nodes but they fit in one decoder, create final top level
    if len(current_level) > 1:
        top_node = Node(current_level)
        blocks_by_level.append([top_node])

    blocks_by_level.reverse()
    for lvl, nodes in enumerate(blocks_by_level, start=1):
        for i, n in enumerate(nodes):
            n.name = f"L{lvl}{chr(ord('a') + i)}"

    out = []
    for nodes in reversed(blocks_by_level):
        for node in nodes:
            out.append("addressmap {")
            
            # Add existing properties
            for prop in properties:
                out.append(f"   {prop.strip()}")
            
            # Check if this is the top-level decoder
            is_top_level = (nodes == blocks_by_level[0])
            
            # Add input pipeline stage property if needed
            needs_input_pipeline = False
            if pipeline_everywhere:
                needs_input_pipeline = True
            elif is_top_level and 'TOP' in pipeline_stages:
                # Check if any top-level node is in the TOP pipeline list
                if node.name in pipeline_stages['TOP']:
                    needs_input_pipeline = True
            
            if needs_input_pipeline:
                out.append(f"   property addressmap_bus_input_pipeline_stage = true;")
            
            # Add output pipeline stage property if any child needs it
            needs_output_pipeline = False
            if pipeline_everywhere:
                needs_output_pipeline = True
            else:
                # Check if any child has pipeline enabled
                for c in node.children:
                    if isinstance(c, Node):
                        child_name = c.name
                        if node.name in pipeline_stages and child_name in pipeline_stages[node.name]:
                            needs_output_pipeline = True
                            break
                    else:
                        inst, mod = c
                        if node.name in pipeline_stages and inst in pipeline_stages[node.name]:
                            needs_output_pipeline = True
                            break
            
            if needs_output_pipeline:
                out.append(f"   property addressmap_bus_output_pipeline_stage = true;")
            
            # Add children
            out.append("")
            for c in node.children:
                if isinstance(c, Node):
                    out.append(f"   {c.name} decoder_{c.name};")
                else:
                    inst, mod = c
                    out.append(f"   {mod} {inst};")
            out.append(f"}} {node.name};\n")
    return "\n".join(out), blocks_by_level[0]


# --- Simple ASCII tree printer ---
def print_tree(top_nodes):
    def _print(node, prefix="", is_last=True):
        connector = "`-- " if is_last else "|-- "
        node_name = node.name if node.name else "None"
        print(prefix + connector + node_name)
        new_prefix = prefix + ("    " if is_last else "|   ")
        for i, c in enumerate(node.children):
            last = i == len(node.children)-1
            if isinstance(c, Node):
                _print(c, new_prefix, last)
            else:
                leaf_connector = "`-- " if last else "|-- "
                print(new_prefix + leaf_connector + f"{c} (leaf)")
    print("\n=== Decoder Tree ===")
    for i, n in enumerate(top_nodes):
        _print(n, "", i == len(top_nodes)-1)
    print("====================\n")


# --- CSR helpers ---
def get_top_decoder(input_decoder_csr):
    with open(input_decoder_csr, "r") as f:
        text = f.read()
    return re.search(r"(addressmap\s*\{.*?\}\s*\w+\s*;)", text, re.DOTALL), text

def get_header(input_decoder_csr):
    top_decoder_match, text = get_top_decoder(input_decoder_csr)
    return text[:top_decoder_match.start()].strip() if top_decoder_match else ""

def get_addressmap_properties(input_decoder_csr):
    top_decoder_match, _ = get_top_decoder(input_decoder_csr)
    return re.findall(r"^\s*property.*?;$", top_decoder_match.group(1), re.MULTILINE) if top_decoder_match else []


# --- Collect all names recursively ---
def collect_all_names(nodes):
    names = []
    def _collect(node):
        names.append((node.name, False))
        for c in node.children:
            if isinstance(c, Node):
                _collect(c)
            else:
                names.append((c, True))
    for n in nodes:
        _collect(n)
    return names


# --- Runme headers ---
def generate_runme_and_headers(all_names, out_dir, leaf_paths, output_decoder_csr,
                               vendor, library, version):
    """
    Generate runme.sh for decoders and leaves.
    
    all_names: list of tuples (name, is_leaf)
    """

    runme_path = os.path.join(out_dir, "runme.sh")
    with open(runme_path, "w") as runme:
        runme.write("#!/bin/bash\n\n")
        runme.write("# Auto-generated CSR compile script\n\n")
        
        for name, is_leaf in all_names:
            header_path = os.path.join(out_dir, f"header_{name}.css")
            with open(header_path, "w") as h:
                h.write(f"{{-smfr-vendor: \"{vendor}\";}}\n")
                h.write(f"{{-smfr-library: \"{library}\";}}\n")
                h.write(f"{{-smfr-component: \"{name}\";}}\n")
                h.write(f"{{-smfr-version: \"{version}\";}}\n")
            
            if is_leaf:
                cmd = (
                    f"csrCompile -v "
                    f"-o {out_dir}/{name} "
                    f"-t ipxact_2009 -t html -t sv "
                    f"{leaf_paths} -c {header_path}"
                )
            else:
                cmd = (
                    f"csrCompile -v "
                    f"-o {out_dir}/{name} "
                    f"-t ipxact_2009 -a {name} -t html -t sv "
                    f"{leaf_paths} {output_decoder_csr} "
                    f"-c {header_path}"
                )
            runme.write(cmd + "\n")
    
    os.chmod(runme_path, 0o755)

def generate_runme_packager(all_names, out_dir, library, bus_root, bus_protocol, top_nodes):
    """
    Generate runme_packager.sh for all decoders + user leaves.
    """

    # Compute absdef from bus_protocol string (AMBA_3_APB \u2192 ['amba.com','AMBA3','APB_rtl','r2p0_0'])
    parts = bus_protocol.split("_")
    family = f"{parts[0]}{parts[1]}"     # e.g., 'AMBA3'
    bus = parts[2]                        # e.g., 'APB'
    version = "r2p0_0"                    # hardcoded default
    absdef = [bus_root, family, f"{bus}_rtl", version]
    absdef_str = str(absdef)              # string representation for shell Python snippet

    # Build a mapping from node name to its children
    node_children_map = {}
    def build_children_map(nodes):
        for node in nodes:
            if hasattr(node, 'name') and hasattr(node, 'children'):
                children_names = []
                for c in node.children:
                    if isinstance(c, Node):
                        children_names.append(c.name)
                        build_children_map([c])
                    elif isinstance(c, tuple):
                        # Leaf is a tuple (instance, module)
                        children_names.append(c[0])  # Use instance name for unique identification
                    else:
                        # Old format: just string
                        children_names.append(c)
                node_children_map[node.name] = children_names
    
    build_children_map(top_nodes)
    
    packager_path = os.path.join(out_dir, "runme_packager.sh")
    with open(packager_path, "w") as runme:
        runme.write("#!/bin/bash\n\n")
        runme.write("# Auto-generated packager run script\n\n")
        
        # Create/clean work directory
        runme.write("# Create or clean work directory\n")
        runme.write("if [ -d \"work\" ]; then\n")
        runme.write("    rm -rf work\n")
        runme.write("fi\n")
        runme.write("mkdir -p work\n\n")

        for name, is_leaf in all_names:
            # Component directory inside work (cslPackagerSetup will create work/{name})
            runme.write(f"cslPackagerSetup -name {name} -lib {library} -mod_dir work/{name} -catalog catalog.xml\n")
            runme.write(f"cd work/{name}\n")
            runme.write(f"sed -i 's|^MOD_DIR *=.*|MOD_DIR = .|' csl/Makefile.{name}\n\n")

            # Edit *_packagerConfigs.py
            cfg_file = f"csl/{name}_packagerConfigs.py"
            runme.write(f"if [ -f \"{cfg_file}\" ]; then\n")
            runme.write("    python3 - << 'END_PYTHON'\n")
            runme.write("import os, re\n")
            runme.write(f"cfg_file = '{cfg_file}'\n")
            runme.write("if os.path.exists(cfg_file):\n")
            runme.write("    with open(cfg_file, 'r') as f:\n")
            runme.write("        content = f.read()\n")
            runme.write("    match = re.search(r'(vlnv\\s*=\\s*\\[.*?\\])', content, flags=re.DOTALL)\n")
            runme.write("    if match:\n")
            runme.write("        content = content[:match.end()]\n")
            runme.write(f"    content += '\\n\\nviews=[{{\"name\":\"hdl_view\",\"fileList\":[\"../../../work/{name}.sv\"]}}]'\n")
            runme.write(f"    content += '\\nregisterComponents=[{{\"path\":\"./../../work/{name}.xml\"}}]'\n")
            runme.write("    with open(cfg_file, 'w') as f:\n")
            runme.write("        f.write(content)\n")
            runme.write("END_PYTHON\n")
            runme.write("fi\n\n")

            # Edit *_packagerCustomization.py
            cust_file = f"csl/{name}_packagerCustomization.py"
            runme.write(f"if [ -f \"{cust_file}\" ]; then\n")
            runme.write("    python3 - << 'END_PYTHON'\n")
            runme.write("import os\n")
            runme.write(f"cust_file = '{cust_file}'\n")
            runme.write(f"absdef = {absdef_str}\n\n")
            runme.write("with open(cust_file,'r') as f:\n")
            runme.write("    lines = f.readlines()\n")
            runme.write("header = []\n")
            runme.write("for line in lines:\n")
            runme.write("    header.append(line)\n")
            runme.write("    if line.strip().startswith('from csl'):\n")
            runme.write("        break\n")
            runme.write("new_content = ''.join(header) + '\\n'\n\n")

            # Get children for this decoder from the map
            runme.write(f"node_children_map = {node_children_map}\n")
            runme.write(f"children = node_children_map.get('{name}', [])\n")
            runme.write("\n")

            # Add slave interface
            runme.write(f"new_content += f\"component.automapBusInterface(\\n\"\n")
            runme.write(f"new_content += f\"    '-name', 'apb_slave_{name}_if',\\n\"\n")
            runme.write(f"new_content += f\"    '-mode', 'slave',\\n\"\n")
            runme.write(f"new_content += f\"    '-absdef', {absdef_str},\\n\"\n")
            runme.write(f"new_content += f\"    '-pregex', 'decoder_,',\\n\"\n")
            runme.write(f"new_content += f\"    '-threshold', 70\\n\"\n")
            runme.write(f"new_content += f\")\\n\"\n")

            # Add master interfaces for each child
            runme.write("for child in children:\n")
            runme.write("    new_content += f\"component.automapBusInterface(\\n\"\n")
            runme.write("    new_content += f\"    '-name', 'apb_master_{child}_if',\\n\"\n")
            runme.write("    new_content += f\"    '-mode', 'master',\\n\"\n")
            runme.write(f"    new_content += f\"    '-absdef', {absdef_str},\\n\"\n")
            runme.write("    # Use 'decoder_' prefix for decoder children, no prefix for leaf instances\n")
            runme.write("    prefix = 'decoder_' if child in node_children_map else ''\n")
            runme.write("    new_content += f\"    '-pregex', '{prefix}{child}_,',\\n\"\n")
            runme.write("    new_content += f\"    '-threshold', 70\\n\"\n")
            runme.write("    new_content += f\")\\n\"\n\n")

            runme.write("new_content += '\\ncomponent.save()\\n'\n")
            runme.write("with open(cust_file,'w') as f:\n")
            runme.write("    f.write(new_content)\n")
            runme.write("END_PYTHON\n")
            runme.write("fi\n\n")

            # Makefile commands
            runme.write(f"make -f csl/Makefile.{name} clean\n")
            runme.write(f"make -f csl/Makefile.{name} packager\n")
            runme.write("cd ../..\n\n")

        runme.write("echo '=== Packaging complete ==='\n")

    os.chmod(packager_path, 0o755)

# --- Main ---
def main(input_decoder_csr, input_decoder_json, output_decoder_csr, decoders_max_output, tree=False,
         vendor="vendor", library="library", version="1.0",
         leaf_path=".", busIf_lib=None, pipeline_stages_str=None):


    out_dir = os.path.dirname(output_decoder_csr) or "."
    os.makedirs(out_dir, exist_ok=True)

    # Parse pipeline stages from string format "L1a:L2b,L2a:L3c" to dict
    pipeline_stages = None
    if pipeline_stages_str is not None:
        if pipeline_stages_str.strip() == "":
            # Empty string or no value means add pipelines everywhere
            pipeline_stages = True
        else:
            pipeline_stages = {}
            for stage in pipeline_stages_str.split(','):
                stage = stage.strip()
                if ':' in stage:
                    parent, child = stage.split(':', 1)
                    parent = parent.strip()
                    child = child.strip()
                    
                    # Handle top-level input: TOP:L1a, /:L1a, or :L1a all mean input to L1a
                    if parent == '' or parent == '/' or parent.upper() == 'TOP':
                        parent = 'TOP'
                    
                    if parent not in pipeline_stages:
                        pipeline_stages[parent] = []
                    pipeline_stages[parent].append(child)

    # Load JSON and identify leaves
    root = csr.load_json(input_decoder_json)
    topMap = root.top_level_addressmaps[0]
    leaves = [(am.identifier, am.template_macro_name) for am in topMap.addressmaps]
    user_leaf_names = list(dict.fromkeys(mod for _, mod in leaves))
    header = get_header(input_decoder_csr)
    properties = get_addressmap_properties(input_decoder_csr)

    # Generate decoder hierarchy
    body, top_nodes = generate_decoder_hierarchy(
        leaves, properties, decoders_max_output, pipeline_stages
    )
    output_text = header + "\n\n" + body

    # Write output CSR
    with open(output_decoder_csr, "w") as f:
        f.write(output_text)

    if tree:
        print_tree(top_nodes)

    # Collect decoder names (exclude leaf instances)
    decoder_names = [(name, is_leaf) for name, is_leaf in collect_all_names(top_nodes) if not is_leaf]
    
    # Generate runme.sh for decoders + unique leaf modules
    generate_runme_and_headers(
        decoder_names + [(name, True) for name in user_leaf_names],
        out_dir,
        leaf_path,
        output_decoder_csr=output_decoder_csr,
        vendor=vendor,
        library=library,
        version=version
    )

    # Generate runme_packager.sh for decoders + unique leaf modules
    generate_runme_packager(
        decoder_names + [(name, True) for name in user_leaf_names],
        out_dir,
        library,
        busIf_lib,
        topMap.bus_protocol,
        top_nodes
    )


# --- CLI ---
if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Generate hierarchical decoders and helper scripts for CSR specs.")
    parser.add_argument("-input_decoder_csr", required=True, help="Input CSR file with top decoder")
    parser.add_argument("-input_decoder_json", required=True, help="Input JSON file with decoder hierarchy")
    parser.add_argument("-output_decoder_csr", required=True, help="Output CSR file for generated decoders")
    parser.add_argument("-decoders_max_output", type=int, default=4, help="Maximum outputs per decoder")
    parser.add_argument("-leaf_path", required=True, nargs="+", help="Path(s) to leaf CSR files")
    parser.add_argument("-busIf_lib", required=True, help="Bus interface library (e.g., amba.com)")
    parser.add_argument("-vendor", default="vendor", help="Vendor name for IP-XACT")
    parser.add_argument("-library", default="library", help="Library name for IP-XACT")
    parser.add_argument("-version", default="1.0", help="Version string for IP-XACT")
    parser.add_argument("-tree", action="store_true", help="Print decoder tree visualization")
    parser.add_argument("-pipeline_stages", type=str, nargs='?', const="", default=None,
                        help="Pipeline stages. Use without value or empty string for all connections. "
                             "Specify 'parent:child' pairs (e.g., 'L1a:L2b,L2a:leaf0'). "
                             "For top-level input pipeline, use 'TOP:L1a', '/:L1a', or ':L1a'.")

    args = parser.parse_args()

    leaf_path_str = " ".join(args.leaf_path)

    main(
        input_decoder_csr=args.input_decoder_csr,
        input_decoder_json=args.input_decoder_json,
        output_decoder_csr=args.output_decoder_csr,
        decoders_max_output=args.decoders_max_output,
        leaf_path=leaf_path_str,
        vendor=args.vendor,
        library=args.library,
        version=args.version,
        tree=args.tree,
        busIf_lib=args.busIf_lib,
        pipeline_stages_str=args.pipeline_stages
    )
