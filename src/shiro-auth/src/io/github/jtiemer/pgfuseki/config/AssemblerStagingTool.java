package io.github.jtiemer.pgfuseki.config;

import java.io.ByteArrayInputStream;
import java.io.OutputStream;
import java.nio.charset.StandardCharsets;
import java.nio.file.Files;
import java.nio.file.Path;
import java.util.ArrayDeque;
import java.util.ArrayList;
import java.util.Deque;
import java.util.HashSet;
import java.util.List;
import java.util.Set;
import org.apache.jena.rdf.model.Model;
import org.apache.jena.rdf.model.ModelFactory;
import org.apache.jena.rdf.model.Property;
import org.apache.jena.rdf.model.RDFNode;
import org.apache.jena.rdf.model.Resource;
import org.apache.jena.rdf.model.Statement;
import org.apache.jena.rdf.model.StmtIterator;
import org.apache.jena.riot.Lang;
import org.apache.jena.riot.RDFDataMgr;
import org.apache.jena.riot.RDFFormat;
import org.apache.jena.vocabulary.RDF;

/**
 * Structural Apache Jena RDF assembler resolver for offline cold-restore and bulk-load Lucene indexing (#177, #178).
 *
 * <p>Replaces fragile line-oriented {@code grep}/{@code sed} rewriting by parsing {@code config.ttl} with Jena RIOT,
 * locating the requested {@code fuseki:Service}, extracting only its {@code text:TextDataset} subgraph (preserving
 * entity maps, multilingual settings, and custom analyzers), rewriting only that dataset's {@code tdb2:location}
 * and {@code text:directory}, and validating every effective path before writing {@code --out}.
 */
public final class AssemblerStagingTool {
    private static final String FUSEKI_NS = "http://jena.apache.org/fuseki#";
    private static final String TDB2_NS = "http://jena.apache.org/2016/tdb#";
    private static final String TEXT_NS = "http://jena.apache.org/text#";

    private AssemblerStagingTool() {}

    public static final class ResolutionResult {
        private final boolean hasLucene;
        private final String resolvedServiceName;

        public ResolutionResult(boolean hasLucene, String resolvedServiceName) {
            this.hasLucene = hasLucene;
            this.resolvedServiceName = resolvedServiceName;
        }

        public boolean hasLucene() {
            return hasLucene;
        }

        public String resolvedServiceName() {
            return resolvedServiceName;
        }
    }

    public static void main(String[] args) {
        Path configPath = null;
        String dataset = null;
        String tdbDir = null;
        String luceneDir = null;
        Path outPath = null;

        for (int i = 0; i < args.length; i++) {
            switch (args[i]) {
                case "--config" -> configPath = Path.of(requireArg(args, ++i, "--config"));
                case "--dataset" -> dataset = requireArg(args, ++i, "--dataset");
                case "--tdb-dir" -> tdbDir = requireArg(args, ++i, "--tdb-dir");
                case "--lucene-dir" -> luceneDir = requireArg(args, ++i, "--lucene-dir");
                case "--out" -> outPath = Path.of(requireArg(args, ++i, "--out"));
                default -> {
                    System.err.println("ERROR: Unknown argument: " + args[i]);
                    System.exit(2);
                }
            }
        }

        if (configPath == null || dataset == null || tdbDir == null || luceneDir == null || outPath == null) {
            System.err.println(
                "ERROR: Required arguments: --config <path> --dataset <name> --tdb-dir <path> "
                    + "--lucene-dir <path> --out <path>"
            );
            System.exit(2);
        }

        try {
            ResolutionResult res = resolveAndWrite(configPath, dataset, tdbDir, luceneDir, outPath);
            System.out.println("HAS_LUCENE=" + res.hasLucene());
            System.out.println("RESOLVED_SERVICE=" + res.resolvedServiceName());
        } catch (IllegalArgumentException exc) {
            System.err.println("ERROR: " + exc.getMessage());
            System.exit(2);
        } catch (Exception exc) {
            System.err.println("ERROR: Failed to parse/resolve assembler " + configPath + ": " + exc.getMessage());
            System.exit(2);
        }
    }

    public static ResolutionResult resolveAndWrite(
        Path configPath,
        String datasetName,
        String targetTdbDir,
        String targetLuceneDir,
        Path outPath
    ) throws Exception {
        if (!Files.isRegularFile(configPath)) {
            throw new IllegalArgumentException("Assembler config file not found: " + configPath);
        }
        String normTarget = normalizeDatasetName(datasetName);
        if (normTarget.isEmpty()) {
            throw new IllegalArgumentException("Dataset name must not be empty");
        }
        if (targetTdbDir == null || targetTdbDir.isBlank() || targetLuceneDir == null || targetLuceneDir.isBlank()) {
            throw new IllegalArgumentException("Target TDB and Lucene directories must not be blank");
        }

        String rawTtl = Files.readString(configPath, StandardCharsets.UTF_8);
        if (rawTtl.contains("${DATASET_NAME}")) {
            rawTtl = rawTtl.replace("${DATASET_NAME}", normTarget);
        }

        Model model = ModelFactory.createDefaultModel();
        RDFDataMgr.read(model, new ByteArrayInputStream(rawTtl.getBytes(StandardCharsets.UTF_8)), Lang.TURTLE);

        Resource fusekiServiceType = model.createResource(FUSEKI_NS + "Service");
        Property fusekiName = model.createProperty(FUSEKI_NS, "name");
        Property fusekiDataset = model.createProperty(FUSEKI_NS, "dataset");
        Resource textDatasetType = model.createResource(TEXT_NS + "TextDataset");
        Property textDatasetProp = model.createProperty(TEXT_NS, "dataset");
        Property textIndexProp = model.createProperty(TEXT_NS, "index");
        Property textDirectoryProp = model.createProperty(TEXT_NS, "directory");
        Resource tdb2DatasetType = model.createResource(TDB2_NS + "DatasetTDB2");
        Property tdb2LocationProp = model.createProperty(TDB2_NS, "location");

        List<Resource> allServices = new ArrayList<>();
        List<Resource> exactMatches = new ArrayList<>();
        StmtIterator svcIter = model.listStatements(null, RDF.type, fusekiServiceType);
        while (svcIter.hasNext()) {
            Resource svc = svcIter.nextStatement().getSubject();
            allServices.add(svc);
            List<Statement> names = svc.listProperties(fusekiName).toList();
            for (Statement st : names) {
                if (st.getObject().isLiteral()) {
                    String normalized = normalizeDatasetName(st.getString());
                    if (normTarget.equals(normalized)) {
                        exactMatches.add(svc);
                        break;
                    }
                }
            }
        }

        Resource selectedService;
        String resolvedName;
        if (exactMatches.size() > 1) {
            throw new IllegalArgumentException(
                "Ambiguous assembler: multiple fuseki:Service resources match dataset '" + normTarget + "'"
            );
        } else if (exactMatches.size() == 1) {
            selectedService = exactMatches.get(0);
            resolvedName = normTarget;
        } else if (allServices.size() == 1) {
            // Support single-service shipped default config overridden via DATASET_NAME / --target-dataset.
            Resource only = allServices.get(0);
            Statement nameStmt = only.getProperty(fusekiName);
            String onlyName = (nameStmt != null && nameStmt.getObject().isLiteral())
                ? normalizeDatasetName(nameStmt.getString())
                : "";
            if ("default".equals(onlyName)) {
                selectedService = only;
                resolvedName = onlyName;
            } else {
                throw new IllegalArgumentException(
                    "No fuseki:Service found for dataset '" + normTarget + "' (available: '" + onlyName + "')"
                );
            }
        } else {
            throw new IllegalArgumentException(
                "No fuseki:Service found for dataset '" + normTarget + "' across " + allServices.size() + " service(s)"
            );
        }

        List<Statement> dsStmts = selectedService.listProperties(fusekiDataset).toList();
        if (dsStmts.size() != 1 || !dsStmts.get(0).getObject().isResource()) {
            throw new IllegalArgumentException(
                "Selected service '" + resolvedName + "' must declare exactly one fuseki:dataset resource"
            );
        }
        Resource datasetRes = dsStmts.get(0).getResource();

        boolean isTextDataset = datasetRes.hasProperty(RDF.type, textDatasetType)
            || (datasetRes.hasProperty(textDatasetProp) && datasetRes.hasProperty(textIndexProp));
        if (!isTextDataset) {
            // Plain non-Lucene TDB2 dataset: valid, no Lucene indexing needed.
            if (datasetRes.hasProperty(RDF.type, tdb2DatasetType) || datasetRes.hasProperty(tdb2LocationProp)) {
                return new ResolutionResult(false, resolvedName);
            }
            throw new IllegalArgumentException(
                "Unsupported dataset assembler shape for service '" + resolvedName
                    + "' (expected text:TextDataset or tdb2:DatasetTDB2)"
            );
        }

        List<Statement> innerDsStmts = datasetRes.listProperties(textDatasetProp).toList();
        List<Statement> indexStmts = datasetRes.listProperties(textIndexProp).toList();
        if (innerDsStmts.size() != 1 || !innerDsStmts.get(0).getObject().isResource()) {
            throw new IllegalArgumentException(
                "text:TextDataset for '" + resolvedName + "' must declare exactly one text:dataset resource"
            );
        }
        if (indexStmts.size() != 1 || !indexStmts.get(0).getObject().isResource()) {
            throw new IllegalArgumentException(
                "text:TextDataset for '" + resolvedName + "' must declare exactly one text:index resource"
            );
        }

        Resource tdbRes = innerDsStmts.get(0).getResource();
        Resource indexRes = indexStmts.get(0).getResource();

        if (!tdbRes.hasProperty(tdb2LocationProp)) {
            throw new IllegalArgumentException(
                "Wrapped text:dataset for '" + resolvedName + "' does not declare tdb2:location (unsupported shape)"
            );
        }
        if (!indexRes.hasProperty(textDirectoryProp)) {
            throw new IllegalArgumentException(
                "Wrapped text:index for '" + resolvedName + "' does not declare text:directory (unsupported shape)"
            );
        }

        // Extract ONLY the reachable RDF subgraph rooted at datasetRes (excludes unrelated services/datasets).
        Model scoped = extractReachableSubgraph(model, datasetRes);

        Resource scopedTdb = tdbRes.inModel(scoped);
        Resource scopedIndex = indexRes.inModel(scoped);
        Property scopedTdbLoc = scoped.createProperty(TDB2_NS, "location");
        Property scopedTextDir = scoped.createProperty(TEXT_NS, "directory");

        scopedTdb.removeAll(scopedTdbLoc);
        scopedTdb.addProperty(scopedTdbLoc, targetTdbDir);
        scopedIndex.removeAll(scopedTextDir);
        scopedIndex.addProperty(scopedTextDir, targetLuceneDir);

        // Strict post-rewrite invariant validation: every effective storage path in the output must match target paths.
        List<Statement> outTdbLocs = scoped.listStatements(null, scopedTdbLoc, (RDFNode) null).toList();
        List<Statement> outTextDirs = scoped.listStatements(null, scopedTextDir, (RDFNode) null).toList();
        if (outTdbLocs.size() != 1
            || !outTdbLocs.get(0).getObject().isLiteral()
            || !targetTdbDir.equals(outTdbLocs.get(0).getString())) {
            throw new IllegalArgumentException("Post-rewrite validation failed for tdb2:location");
        }
        if (outTextDirs.size() != 1
            || !outTextDirs.get(0).getObject().isLiteral()
            || !targetLuceneDir.equals(outTextDirs.get(0).getString())) {
            throw new IllegalArgumentException("Post-rewrite validation failed for text:directory");
        }

        if (outPath.getParent() != null) {
            Files.createDirectories(outPath.getParent());
        }
        try (OutputStream out = Files.newOutputStream(outPath)) {
            RDFDataMgr.write(out, scoped, RDFFormat.TURTLE_PRETTY);
        }
        return new ResolutionResult(true, resolvedName);
    }

    private static Model extractReachableSubgraph(Model source, Resource root) {
        Model out = ModelFactory.createDefaultModel();
        out.setNsPrefixes(source.getNsPrefixMap());
        Deque<Resource> queue = new ArrayDeque<>();
        Set<Resource> visited = new HashSet<>();
        queue.add(root);
        visited.add(root);
        while (!queue.isEmpty()) {
            Resource current = queue.poll();
            StmtIterator it = source.listStatements(current, null, (RDFNode) null);
            while (it.hasNext()) {
                Statement st = it.nextStatement();
                out.add(st);
                if (st.getObject().isResource()) {
                    Resource obj = st.getResource();
                    if (visited.add(obj)) {
                        queue.add(obj);
                    }
                }
            }
        }
        return out;
    }

    private static String normalizeDatasetName(String raw) {
        if (raw == null) {
            return "";
        }
        String trimmed = raw.trim();
        while (trimmed.startsWith("/")) {
            trimmed = trimmed.substring(1);
        }
        while (trimmed.endsWith("/")) {
            trimmed = trimmed.substring(0, trimmed.length() - 1);
        }
        return trimmed;
    }

    private static String requireArg(String[] args, int idx, String flag) {
        if (idx >= args.length) {
            throw new IllegalArgumentException("Missing value for " + flag);
        }
        return args[idx];
    }
}
