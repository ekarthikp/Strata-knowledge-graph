import com.sun.source.tree.*;
import com.sun.source.util.*;
import java.io.*;
import java.nio.file.*;
import java.util.*;
import java.util.stream.*;
import javax.lang.model.element.*;
import javax.lang.model.type.*;
import javax.lang.model.util.*;
import javax.tools.*;

/**
 * Reference call graph, type hierarchy and overrides from javac, for building benchmark gold answers.
 *
 *   java -Xmx5g JavacGraph.java ROOT OUT.tsv SOURCEPATH TARGET_DIR...
 *
 * TARGET_DIRs (relative to ROOT) are compiled; SOURCEPATH supplies other classes javac may need.
 * Nothing outside ROOT/SOURCEPATH is available (no android.jar, no AIDL-generated code), so calls
 * whose receiver type cannot be resolved are missing: the result is a lower bound.
 *
 * Rows (tab-separated):
 *   M  key  file  line  endline  binaryClass  name  enclosingNamedMethodKey
 *   C  callerKey  file  line  calleeKey  kind(call|mref|new)
 *   T  file  line  kind  binaryName  super1,super2,...  enclosingNamedMethodKey
 *   O  methodKey  overriddenKey
 * A key is file:line of a method declared in the targets, or ext:BinaryClass#name for others.
 */
public class JavacGraph {
    static Path root;
    static Trees trees;
    static Elements els;
    static Types types;
    static Map<Element, String> keys = new HashMap<>();
    static PrintWriter out;

    public static void main(String[] a) throws Exception {
        root = Paths.get(a[0]).toRealPath();
        out = new PrintWriter(new BufferedWriter(new FileWriter(a[1])));
        List<File> files = new ArrayList<>();
        for (int i = 3; i < a.length; i++)
            try (Stream<Path> s = Files.walk(root.resolve(a[i]))) {
                s.filter(p -> p.toString().endsWith(".java") && !p.getFileName().toString().endsWith("-info.java"))
                    .forEach(p -> files.add(p.toFile()));
            }
        JavaCompiler jc = ToolProvider.getSystemJavaCompiler();
        DiagnosticCollector<JavaFileObject> diags = new DiagnosticCollector<>();
        StandardJavaFileManager fm = jc.getStandardFileManager(diags, null, null);
        List<String> opts = List.of("-proc:none", "-nowarn", "-Xlint:none", "-implicit:none", "-sourcepath", a[2],
                "-XDshould-stop.ifError=FLOW", "-XDshould-stop.ifNoError=FLOW", "-Xmaxerrs", "1000000");
        JavacTask task = (JavacTask) jc.getTask(null, fm, diags, opts, null, fm.getJavaFileObjectsFromFiles(files));
        List<CompilationUnitTree> units = new ArrayList<>();
        task.parse().forEach(units::add);
        task.analyze();
        trees = Trees.instance(task);
        els = task.getElements();
        types = task.getTypes();
        SourcePositions sp = trees.getSourcePositions();
        System.err.println("units " + units.size() + ", diagnostics " + diags.getDiagnostics().size());
        // pass 1: keys of every method declared in the targets
        for (CompilationUnitTree cu : units) {
            String file = rel(cu);
            LineMap lm = cu.getLineMap();
            new TreePathScanner<Void, Void>() {
                @Override public Void visitMethod(MethodTree m, Void v) {
                    Element e = trees.getElement(getCurrentPath());
                    long pos = namePos(cu, m, sp);
                    if (e != null && pos >= 0) keys.put(e, file + ":" + lm.getLineNumber(pos));
                    return super.visitMethod(m, v);
                }
            }.scan(cu, null);
        }
        // pass 2: rows
        for (CompilationUnitTree cu : units) {
            String file = rel(cu);
            LineMap lm = cu.getLineMap();
            new TreePathScanner<Void, Void>() {
                Deque<String> methods = new ArrayDeque<>();   // enclosing method keys (innermost first)
                Deque<String> named = new ArrayDeque<>();     // enclosing methods of named classes only

                String cur() { return methods.isEmpty() ? file + ":<init>" : methods.peek(); }
                String curNamed() { return named.isEmpty() ? "" : named.peek(); }

                @Override public Void visitClass(ClassTree c, Void v) {
                    Element e = trees.getElement(getCurrentPath());
                    long pos = sp.getStartPosition(cu, c);
                    boolean anon = c.getSimpleName().length() == 0;
                    if (e instanceof TypeElement te && pos >= 0) {
                        List<String> sup = new ArrayList<>();
                        if (te.getSuperclass().getKind() == TypeKind.DECLARED) sup.add(bin(te.getSuperclass()));
                        for (TypeMirror t : te.getInterfaces()) sup.add(bin(t));
                        String kind = anon ? "anon" : te.getKind().toString().toLowerCase();
                        out.println(String.join("\t", "T", file, "" + lm.getLineNumber(pos), kind,
                                els.getBinaryName(te).toString(), String.join(",", sup), anon ? curNamed() : ""));
                    }
                    Deque<String> saveM = methods;
                    if (!anon) { named.push(""); }
                    methods = new ArrayDeque<>();
                    super.visitClass(c, v);
                    methods = saveM;
                    if (!anon) named.pop();
                    return null;
                }

                @Override public Void visitMethod(MethodTree m, Void v) {
                    Element e = trees.getElement(getCurrentPath());
                    String key = e != null ? keys.get(e) : null;
                    if (key == null) return super.visitMethod(m, v);
                    long end = sp.getEndPosition(cu, m);
                    TypeElement owner = (TypeElement) e.getEnclosingElement();
                    boolean inNamed = owner.getNestingKind() != NestingKind.ANONYMOUS && owner.getNestingKind() != NestingKind.LOCAL;
                    out.println(String.join("\t", "M", key, file, key.substring(key.lastIndexOf(':') + 1),
                            "" + (end >= 0 ? lm.getLineNumber(end) : -1), els.getBinaryName(owner).toString(),
                            e.getSimpleName().toString(), inNamed ? key : curNamed()));
                    if (e instanceof ExecutableElement ex) overrides(ex, owner, key);
                    methods.push(key);
                    if (inNamed) named.push(key);
                    super.visitMethod(m, v);
                    methods.pop();
                    if (inNamed) named.pop();
                    return null;
                }

                @Override public Void visitMethodInvocation(MethodInvocationTree t, Void v) {
                    emit(trees.getElement(getCurrentPath()), t, "call");
                    return super.visitMethodInvocation(t, v);
                }

                @Override public Void visitMemberReference(MemberReferenceTree t, Void v) {
                    emit(trees.getElement(getCurrentPath()), t, "mref");
                    TypeMirror tm = trees.getTypeMirror(getCurrentPath());
                    if (tm != null && tm.getKind() == TypeKind.DECLARED)
                        out.println(String.join("\t", "T", file, "" + line(t), "mref", t.toString(), bin(tm), curNamed()));
                    return super.visitMemberReference(t, v);
                }

                @Override public Void visitNewClass(NewClassTree t, Void v) {
                    emit(trees.getElement(getCurrentPath()), t, "new");
                    return super.visitNewClass(t, v);
                }

                @Override public Void visitLambdaExpression(LambdaExpressionTree t, Void v) {
                    TypeMirror tm = trees.getTypeMirror(getCurrentPath());
                    if (tm != null && tm.getKind() == TypeKind.DECLARED)
                        out.println(String.join("\t", "T", file, "" + line(t), "lambda", "", bin(tm), curNamed()));
                    return super.visitLambdaExpression(t, v);
                }

                long line(Tree t) { long p = sp.getStartPosition(cu, t); return p >= 0 ? lm.getLineNumber(p) : -1; }

                void emit(Element e, Tree t, String kind) {
                    if (!(e instanceof ExecutableElement)) {
                        String nm = t instanceof MethodInvocationTree mi ? mi.getMethodSelect().toString() : t.getKind().toString();
                        out.println(String.join("\t", "U", cur(), file, "" + line(t), nm.replace('\t', ' ').replace('\n', ' '), kind, curNamed()));
                        return;
                    }
                    String callee = keyOf(e);
                    out.println(String.join("\t", "C", cur(), file, "" + line(t), callee, kind, curNamed()));
                }
            }.scan(cu, null);
        }
        out.close();
    }

    static long namePos(CompilationUnitTree cu, MethodTree m, SourcePositions sp) {
        long start = sp.getStartPosition(cu, m);
        if (start < 0) return start;
        try {
            String src = cu.getSourceFile().getCharContent(true).toString();
            String name = m.getName().toString().equals("<init>") ? null : m.getName().toString();
            long body = m.getBody() != null ? sp.getStartPosition(cu, m.getBody()) : sp.getEndPosition(cu, m);
            if (name != null) {
                int i = src.indexOf(name + "(", (int) start), j = src.indexOf(name + " (", (int) start);
                int k = i < 0 ? j : (j < 0 ? i : Math.min(i, j));
                if (k >= 0 && (body < 0 || k < body)) return k;
            }
        } catch (IOException ignored) { }
        return start;
    }

    static void overrides(ExecutableElement m, TypeElement owner, String key) {
        if (m.getKind() != ElementKind.METHOD || m.getModifiers().contains(Modifier.STATIC)) return;
        Set<TypeElement> seen = new HashSet<>();
        Deque<TypeMirror> todo = new ArrayDeque<>(types.directSupertypes(owner.asType()));
        while (!todo.isEmpty()) {
            TypeMirror t = todo.pop();
            if (t.getKind() != TypeKind.DECLARED) continue;
            TypeElement te = (TypeElement) ((DeclaredType) t).asElement();
            if (!seen.add(te)) continue;
            for (Element x : te.getEnclosedElements())
                if (x instanceof ExecutableElement other && other.getSimpleName().equals(m.getSimpleName())
                        && els.overrides(m, other, owner))
                    out.println("O\t" + key + "\t" + keyOf(other));
            todo.addAll(types.directSupertypes(t));
        }
    }

    static String keyOf(Element e) {
        String k = keys.get(e);
        if (k != null) return k;
        Element o = e.getEnclosingElement();
        String cls = o instanceof TypeElement te ? els.getBinaryName(te).toString() : "?";
        return "ext:" + cls + "#" + e.getSimpleName();
    }

    static String bin(TypeMirror t) {
        if (t.getKind() != TypeKind.DECLARED) return t.toString();
        return els.getBinaryName((TypeElement) ((DeclaredType) t).asElement()).toString();
    }

    static String rel(CompilationUnitTree cu) {
        try { return root.relativize(Paths.get(cu.getSourceFile().toUri()).toRealPath()).toString(); }
        catch (IOException e) { return cu.getSourceFile().getName(); }
    }
}
