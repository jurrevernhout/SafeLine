import csv
import io
from rdflib import Graph, Namespace, Literal, RDF, XSD, URIRef

from deidentify import deidentify_row, load_key

BASE = "http://fieldlab2.org/data/"
SORD = Namespace("http://fieldlab2.org/ontology/sord#")
SCHEMA = Namespace("http://schema.org/")
GEO = Namespace("http://www.w3.org/2003/01/geo/wgs84_pos#")

def convert(csv_file, output_file):
    """Convert a plaintext CSV file to a de-identified Turtle file (CLI / legacy use)."""
    key = load_key()
    with open(csv_file, newline="", encoding="utf-8") as f:
        g = _build_graph(f, key)
    g.serialize(destination=output_file, format="turtle")


def convert_text(csv_text):
    """Convert CSV content (already decrypted, in memory) to a Turtle string.

    Nothing is written to disk, so no plaintext copy of the reports is left behind.
    Every row is de-identified first (R3.4); raises DeidentificationError if
    DEID_KEY is not set, so nothing identifiable is ever uploaded.
    """
    key = load_key()
    return _build_graph(io.StringIO(csv_text), key).serialize(format="turtle")


def _build_graph(f, key):
    """Build the RDF graph from de-identified rows only.

    The raw CSV row is never read below this point: everything comes from
    `row = deidentify_row(raw_row, key)`, which only contains fields that
    have a rule in deidentify.DEID_RULES.
    """
    g = Graph()
    g.bind("sord", SORD)
    g.bind("schema", SCHEMA)
    g.bind("geo", GEO)

    reader = csv.DictReader(f)

    for raw_row in reader:
        row = deidentify_row(raw_row, key)
        incident_id = row.get("incident_id")  # already a pseudonym (SL-...)
        if not incident_id:
            continue  # skip empty rows

        # -------------------------
        # URIs for this incident
        # -------------------------
        incident_uri = URIRef(BASE + incident_id)
        loc_uri      = URIRef(BASE + "location_"   + incident_id)
        victim_uri   = URIRef(BASE + "victim_"     + incident_id)
        perp_uri     = URIRef(BASE + "perp_"       + incident_id)
        pub_uri      = URIRef(BASE + "publication_" + incident_id)

        # -------------------------
        # INCIDENT
        # -------------------------
        g.add((incident_uri, RDF.type, SORD.SexualViolenceIncident))

        if row.get("org_id"):
            g.add((incident_uri, SORD.organisationId, Literal(row["org_id"])))
        if row.get("input_by"):
            g.add((incident_uri, SORD.inputBy, Literal(row["input_by"])))
        if row.get("date_received"):
            g.add((incident_uri, SORD.dateReportReceived, Literal(row["date_received"], datatype=XSD.gYearMonth)))
        if row.get("date_recorded"):
            g.add((incident_uri, SORD.dateReportRecorded, Literal(row["date_recorded"], datatype=XSD.gYearMonth)))
        
        # Band like "1-6 months" (replaces the exact date_received)
        if row.get("reporting_delay"):
            g.add((incident_uri, SORD.reportingDelay, Literal(row["reporting_delay"])))

        if row.get("incident_date"):
            g.add((incident_uri, SORD.incidentDate, Literal(row["incident_date"], datatype=XSD.gYearMonth)))
        
        # Map time range to schema.org temporal tracking
        if row.get("incident_time_range") and row["incident_time_range"] != "Unknown":
            g.add((incident_uri, SCHEMA.temporal, Literal(row["incident_time_range"])))
            
        if row.get("violence_type"):
            g.add((incident_uri, SORD.violenceType, Literal(row["violence_type"])))
        if row.get("short_desc"):
            g.add((incident_uri, SCHEMA.description, Literal(row["short_desc"])))

        # -------------------------
        # LOCATION
        # -------------------------
        g.add((incident_uri, SORD.hasLocation, loc_uri))
        g.add((loc_uri, RDF.type, SORD.Location))

        if row.get("country"):
            g.add((loc_uri, SORD.country, Literal(row["country"])))
        if row.get("state"):
            g.add((loc_uri, SORD.state, Literal(row["state"])))
        if row.get("town"):
            g.add((loc_uri, SORD.town, Literal(row["town"])))
        if row.get("village"):
            g.add((loc_uri, SORD.village, Literal(row["village"])))
        if row.get("camp"):
            g.add((loc_uri, SORD.camp, Literal(row["camp"])))
            
        # Standards-Aligned GEO Mapping
        if row.get("latitude") and row["latitude"] != "None":
            g.add((loc_uri, GEO.lat, Literal(row["latitude"], datatype=XSD.float)))
        if row.get("longitude") and row["longitude"] != "None":
            g.add((loc_uri, GEO.long, Literal(row["longitude"], datatype=XSD.float)))

        # -------------------------
        # VICTIM
        # -------------------------
        g.add((incident_uri, SORD.hasVictim, victim_uri))
        g.add((victim_uri, RDF.type, SORD.Victim))

        if row.get("num_victims") and row["num_victims"] != "None":
            g.add((incident_uri, SORD.numberOfVictims, Literal(int(float(row["num_victims"])))))
        # Age band (e.g. "18-24"), not the exact age
        if row.get("victim_age"):
            g.add((victim_uri, SORD.ageGroup, Literal(row["victim_age"])))
        if row.get("victim_gender"):
            g.add((victim_uri, SORD.gender, Literal(row["victim_gender"])))

        # -------------------------
        # PERPETRATOR
        # -------------------------
        g.add((incident_uri, SORD.hasPerpetrator, perp_uri))
        g.add((perp_uri, RDF.type, SORD.Perpetrator))

        if row.get("num_perpetrators") and row["num_perpetrators"] != "None":
            g.add((perp_uri, SORD.numberOfPerpetrators, Literal(int(float(row["num_perpetrators"])))))
        if row.get("perp_affiliation"):
            g.add((perp_uri, SORD.affiliation, Literal(row["perp_affiliation"])))

        # -------------------------
        # PUBLICATION
        # -------------------------
        g.add((incident_uri, SORD.hasSource, pub_uri))
        g.add((pub_uri, RDF.type, SORD.Publication))

        if row.get("pub_type"):
            g.add((pub_uri, SORD.publicationType, Literal(row["pub_type"])))
        if row.get("pub_date"):
            g.add((pub_uri, SCHEMA.datePublished, Literal(row["pub_date"], datatype=XSD.gYearMonth)))
        if row.get("pub_link"):
            g.add((pub_uri, SCHEMA.url, Literal(row["pub_link"])))

    return g
