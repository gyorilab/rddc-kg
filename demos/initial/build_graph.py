"""Build the demo graph from example sidecars, demo records and CoGEx.

Usage: python build_graph.py SIDECAR [SIDECAR ...]

CoGEx is queried through its public REST API, which needs no credentials.
The node and edge files are written to neo4j_import/ for Neo4j's bulk
importer.
"""

import json
import os
import sys
from collections import defaultdict

import gilda
import obonet
import requests
from dglink import EdgeSet, NodeSet
from dglink.core.validate_biolink import validate_graph

from rddc_kg.grounder import OBO_RELEASES, get_obo_path
from rddc_kg.mappings import get_mondo_mappings
from rddc_kg.schema import (ALLOWED_TRIPLES, EDGE_ATTRIBUTES,
                            EXTERNAL_TRIPLES, NODE_ATTRIBUTES)
from rddc_kg.sidecar import add_sidecar, load_sidecar, subject_curie

# Synthetic clinical records added for the subjects in the sidecars, which
# contain none: (subject, predicate, concept, raw_type)
RECORDS = [
    ("P0001", "biolink:associated_with", "mondo:0018975", "diagnosis"),
    ("P0001", "biolink:has_phenotype", "hp:0001250", None),
    ("P0001", "biolink:has_phenotype", "hp:0009732", None),
    ("P0001", "biolink:associated_with", "hgnc:7765", "variant"),
    ("P0002", "biolink:associated_with", "mondo:0018997", "diagnosis"),
    ("P0002", "biolink:has_phenotype", "hp:0007359", None),
    ("P0002", "biolink:has_phenotype", "hp:0001639", None),
    ("P0002", "biolink:associated_with", "hgnc:9644", "variant"),
    ("P0003", "biolink:has_phenotype", "hp:0001250", None),
]
ASSOCIATIONS = {
    "mondo": "biolink:CaseToDiseaseAssociation",
    "hp": "biolink:CaseToPhenotypicFeatureAssociation",
    "hgnc": "biolink:CaseToGeneAssociation",
}
CATEGORIES = {
    "mondo": "biolink:Disease",
    "mesh": "biolink:Disease",
    "hp": "biolink:PhenotypicFeature",
    "hgnc": "biolink:Gene",
    "chebi": "biolink:SmallMolecule",
    "wikipathways": "biolink:Pathway",
}
PATHWAY = "wikipathways:WP4223"
PATHWAY_NAME = "Ras signaling"
# Sources of curated drug-target statements in INDRA
TARGET_SOURCES = ["tas", "drugbank", "chembl"]

COGEX_API = "https://discovery.indra.bio/api/"
# The ChEMBL release of the drug indications in CoGEx, which the API does not
# return
CHEMBL_RELEASE = "35"

names = {}

def cogex(function, **params):
    """Return the JSON result of a CoGEx API function."""
    response = requests.post(COGEX_API + function, json=params, timeout=600)
    response.raise_for_status()
    return response.json()


def curie(ns, identifier):
    """Return the CURIE of a CoGEx node, whose CHEBI ids carry the prefix."""
    return f"{ns.lower()}:{identifier.split(':')[-1]}"

def add_edge(edges, subj, pred, obj, source, level, agent, **attrs):
    edges.update_edges({
        ":START_ID": subj, ":END_ID": obj, ":TYPE": pred,
        "primary_knowledge_source": source, "knowledge_level": level,
        "agent_type": agent, "access": "open", **attrs,
    })

def node_curie(node):
    """Return the CURIE of a node from the API, recording its name."""
    c = curie(node["data"]["db_ns"], node["data"]["db_id"])
    names[c] = node["data"]["name"]
    return c


def relations(curies):
    """Return the INDRA relations between the given nodes."""
    for r in cogex("indra_subnetwork_relations",
                   nodes=[c.upper().split(":") for c in curies]):
        subj = curie(r["source_ns"], r["source_id"])
        obj = curie(r["target_ns"], r["target_id"])
        names[subj], names[obj] = r["source_name"], r["target_name"]
        yield subj, obj, r["data"]

def add_records(edges, source):
    """Add the synthetic clinical records as edges from the subjects."""
    for subject, pred, concept, raw_type in RECORDS:
        # The source marks the edge as added for this demo, not from a batch
        add_edge(edges, subject_curie(source, subject), pred, concept,
                 "rddc:example", "observation", "manual_agent",
                 category=ASSOCIATIONS[concept.split(":")[0]],
                 raw_type=raw_type or "", access="controlled")


def load_mesh_mappings(edges):
    # MeSH equivalents of the diagnoses, for drug indications from ChEMBL
    diagnoses = {c for _, _, c, t in RECORDS if t == "diagnosis"}
    mesh = set()
    for m in get_mondo_mappings():
        if (m.subject in diagnoses and m.predicate == "biolink:exact_match"
                and m.object.startswith("mesh:")):
            mesh.add(m.object)
            add_edge(edges, m.subject, m.predicate, m.object, "infores:mondo",
                     "knowledge_assertion", "manual_agent",
                     source_version=OBO_RELEASES["mondo"],
                     mapping_justification="semapv:ManualMappingCuration")
    return diagnoses, mesh


def add_hpo_edges(edges):
    """Add the direct is_a relations between the phenotypes in the graph."""
    hp = obonet.read_obo(get_obo_path("hp"))
    phenotypes = {c for *_, c, _ in RECORDS if c.startswith("hp:")}
    for child in phenotypes:
        for parent in hp.successors(child.upper()):
            if parent.lower() in phenotypes:
                add_edge(edges, child, "biolink:subclass_of", parent.lower(),
                         "infores:hpo", "knowledge_assertion", "manual_agent",
                         source_version=OBO_RELEASES["hp"])
    return hp, phenotypes


def add_cogex_edges(edges, mesh):
    """Add pathway, drug trial, drug target and gene regulation edges from
    CoGEx."""
    members = {node_curie(n)
               for n in cogex("get_genes_for_pathway",
                              pathway=PATHWAY.split(":"))}
    # Drugs in trials for the diagnoses and their curated inhibition targets
    indications = defaultdict(set)
    for disease in mesh:
        for n in cogex("get_drugs_for_indication",
                       indication=disease.split(":")):
            indications[node_curie(n)].add(disease)
    # The statements API takes drugs by name, so its genes are only candidates,
    # checked by CURIE in the relations between them and the drugs
    candidates = {f"hgnc:{s['obj']['db_refs']['HGNC']}"
                  for drug in indications
                  for s in cogex("get_statements", agent=names[drug],
                                 agent_role="subject", rel_types=["Inhibition"],
                                 stmt_sources=TARGET_SOURCES, limit=10000)
                  if "HGNC" in s["obj"]["db_refs"]}
    beliefs = {}
    for drug, target, data in relations(set(indications) | candidates):
        if (drug in indications and target.startswith("hgnc:")
                and data["stmt_type"] == "Inhibition"
                and set(json.loads(data["source_counts"]))
                & set(TARGET_SOURCES)):
            beliefs[drug, target] = max(data["belief"],
                                        beliefs.get((drug, target), 0))
    targets = {t for _, t in beliefs}
    for (drug, target), belief in beliefs.items():
        for disease in indications[drug]:
            add_edge(edges, drug, "biolink:in_clinical_trials_for", disease,
                     "infores:chembl", "knowledge_assertion", "manual_agent",
                     source_version=CHEMBL_RELEASE)
        add_edge(edges, drug, "biolink:affects", target, "infores:indra",
                 "knowledge_assertion", "automated_agent",
                 raw_type="Inhibition", **{"score:float": belief})
    # The statement type with the most evidence for each pair of genes
    evidence = defaultdict(int)
    belief = defaultdict(float)
    for a, b, data in relations(members | targets):
        if data["stmt_type"] in ("Activation", "Inhibition"):
            key = a, b, data["stmt_type"]
            evidence[key] += data["evidence_count"]
            belief[key] = max(belief[key], data["belief"])
    top = {}
    for (a, b, stmt_type), ev in evidence.items():
        if ev >= 20 and ev > evidence.get((a, b, top.get((a, b))), 0):
            top[a, b] = stmt_type
    for (a, b), stmt_type in top.items():
        add_edge(edges, a, "biolink:regulates", b, "infores:indra",
                 "knowledge_assertion", "automated_agent",
                 raw_type=stmt_type, **{"score:float": belief[a, b, stmt_type]})
    genes = {c for *_, c, _ in RECORDS if c.startswith("hgnc:")}
    for gene in genes & members:
        add_edge(edges, gene, "biolink:actively_involved_in", PATHWAY,
                 "infores:wikipathways", "knowledge_assertion", "manual_agent")


def add_concept_nodes(nodes, edges, hp, phenotypes, diagnoses, mesh):
    """Add a named node for every edge end that is not yet in the graph."""
    # Names of the concepts the API does not return: HPO and MONDO from the
    # pinned releases, MeSH from Gilda's terms
    names[PATHWAY] = PATHWAY_NAME
    names.update({c: hp.nodes[c.upper()]["name"] for c in phenotypes})
    mondo = obonet.read_obo(get_obo_path("mondo"))
    names.update({c: mondo.nodes[c.upper()]["name"] for c in diagnoses})
    names.update({f"mesh:{t.id}": t.entry_name
                  for terms in gilda.get_grounder().entries.values()
                  for t in terms if t.db == "MESH" and f"mesh:{t.id}" in mesh})

    concepts = {e[k] for e in edges.edges.values()
                for k in (":START_ID", ":END_ID")}
    concepts -= set(nodes.nodes)
    for c in concepts:
        nodes.update_nodes({
            "curie:ID": c, ":LABEL": CATEGORIES[c.split(":")[0]],
            "name": names.get(c) or c, "access": "open",
        })


def build_kg(nodes, edges, sidecars):
    for sidecar in sidecars:
        add_sidecar(sidecar, nodes, edges)
    add_records(edges, sidecars[0]["sourceId"])
    diagnoses, mesh = load_mesh_mappings(edges)
    hp, phenotypes = add_hpo_edges(edges)
    add_cogex_edges(edges, mesh)
    add_concept_nodes(nodes, edges, hp, phenotypes, diagnoses, mesh)
    return nodes, edges


if __name__ == "__main__":
    
    nodes = NodeSet(attributes=NODE_ATTRIBUTES)
    edges = EdgeSet(attributes=EDGE_ATTRIBUTES)
    
    sidecars = [load_sidecar(path) for path in sys.argv[1:]]

    nodes, edges = build_kg(nodes, edges, sidecars)
    report = validate_graph(nodes, edges, ALLOWED_TRIPLES | EXTERNAL_TRIPLES)
    
    print(json.dumps(report, indent=1))
    os.makedirs("neo4j_import", exist_ok=True)
    nodes.write_node_set("neo4j_import/nodes.tsv")
    edges.write_edge_set("neo4j_import/edges.tsv")