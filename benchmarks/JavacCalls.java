import com.sun.source.tree.*;
import com.sun.source.util.*;
import java.io.*;
import java.nio.file.*;
import java.util.*;
import java.util.stream.*;
import javax.lang.model.element.*;
import javax.tools.*;

/**
 * Lists every method call javac resolves in a source tree, with the place the called method is
 * defined. Nothing is generated or run: javac parses and attributes, then stops.
 *
 *   java JavacCalls.java ROOT OUT.json [SRC_DIR ...]      (SRC_DIR relative to ROOT; default: all)
 *
 * Output: {"functions": [[file, line], ...], "calls": [[file, line, name, [[file, line]]], ...]}
 * (an empty target list = the method is not defined in these sources). Constructor calls are left
 * out: Strata records `new T()` as instantiating T, not as a call.
 */
public class JavacCalls {
    public static void main(String[] a) throws Exception {
        Path root = Paths.get(a[0]).toRealPath();
        List<Path> dirs = new ArrayList<>();
        for (int i = 2; i < a.length; i++) dirs.add(root.resolve(a[i]));
        if (dirs.isEmpty()) dirs.add(root);
        List<File> files = new ArrayList<>();
        for (Path d : dirs)
            try (Stream<Path> s = Files.walk(d)) {
                s.filter(p -> p.toString().endsWith(".java") && !p.getFileName().toString().equals("module-info.java")
                        && !p.getFileName().toString().equals("package-info.java"))
                    .forEach(p -> files.add(p.toFile()));
            }
        JavaCompiler jc = ToolProvider.getSystemJavaCompiler();
        DiagnosticCollector<JavaFileObject> diags = new DiagnosticCollector<>();
        StandardJavaFileManager fm = jc.getStandardFileManager(diags, null, null);
        List<String> opts = List.of("-proc:none", "-nowarn", "-Xlint:none", "-XDshould-stop.ifError=FLOW",
                "-XDshould-stop.ifNoError=FLOW", "-Xmaxerrs", "100000");
        JavacTask task = (JavacTask) jc.getTask(null, fm, diags, opts, null, fm.getJavaFileObjectsFromFiles(files));
        Iterable<? extends CompilationUnitTree> units = task.parse();
        task.analyze();
        Trees trees = Trees.instance(task);
        SourcePositions sp = trees.getSourcePositions();
        StringBuilder fn = new StringBuilder(), calls = new StringBuilder();
        int[] n = {0, 0, 0};
        for (CompilationUnitTree cu : units) {
            String file = root.relativize(Paths.get(cu.getSourceFile().toUri()).toRealPath()).toString();
            LineMap lm = cu.getLineMap();
            new TreePathScanner<Void, Void>() {
                @Override public Void visitMethod(MethodTree m, Void v) {
                    if (m.getBody() != null) {
                        long pos = sp.getStartPosition(cu, m);
                        if (pos >= 0) {
                            if (n[0]++ > 0) fn.append(',');
                            fn.append("[").append(q(file)).append(',').append(lm.getLineNumber(pos)).append(']');
                        }
                    }
                    return super.visitMethod(m, v);
                }
                @Override public Void visitMethodInvocation(MethodInvocationTree t, Void v) {
                    Element e = trees.getElement(getCurrentPath());
                    long pos = sp.getStartPosition(cu, t);
                    ExpressionTree sel = t.getMethodSelect();
                    long npos = sel instanceof MemberSelectTree ? sp.getEndPosition(cu, sel) : pos;
                    if (e instanceof ExecutableElement && e.getKind() == ElementKind.METHOD && pos >= 0) {
                        String target = "";
                        TreePath dp = trees.getPath(e);
                        if (dp != null && dp.getLeaf() instanceof MethodTree) {
                            CompilationUnitTree dcu = dp.getCompilationUnit();
                            long dpos = sp.getStartPosition(dcu, dp.getLeaf());
                            try {
                                String df = root.relativize(Paths.get(dcu.getSourceFile().toUri()).toRealPath()).toString();
                                if (dpos >= 0) target = "[" + q(df) + "," + dcu.getLineMap().getLineNumber(dpos) + "]";
                            } catch (IOException ex) { }
                        }
                        if (n[1]++ > 0) calls.append(',');
                        calls.append("[").append(q(file)).append(',').append(lm.getLineNumber(npos >= 0 ? npos : pos))
                            .append(',').append(q(e.getSimpleName().toString())).append(",[").append(target).append("]]");
                    } else if (e == null || e.getKind() != ElementKind.CONSTRUCTOR) n[2]++;
                    return super.visitMethodInvocation(t, v);
                }
            }.scan(cu, null);
        }
        try (Writer w = Files.newBufferedWriter(Paths.get(a[1]))) {
            w.write("{\"functions\":[" + fn + "],\"calls\":[" + calls + "]}");
        }
        long errs = diags.getDiagnostics().stream().filter(d -> d.getKind() == Diagnostic.Kind.ERROR).count();
        System.out.println(files.size() + " files, " + n[0] + " method bodies, " + n[1] + " calls resolved, " + n[2]
                + " calls javac could not resolve, " + errs + " compile errors -> " + a[1]);
    }

    static String q(String s) { return "\"" + s.replace("\\", "\\\\").replace("\"", "\\\"") + "\""; }
}
