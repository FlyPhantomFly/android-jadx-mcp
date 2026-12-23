import java.io.BufferedWriter;
import java.io.File;
import java.nio.charset.StandardCharsets;
import java.nio.file.Files;
import java.nio.file.Path;
import java.util.ArrayList;
import java.util.Collection;
import java.util.IdentityHashMap;
import java.util.LinkedHashSet;
import java.util.List;
import java.util.Map;
import java.util.Set;
import java.util.TreeSet;

import jadx.api.JadxArgs;
import jadx.api.JadxDecompiler;
import jadx.api.JavaClass;
import jadx.api.plugins.input.data.ICodeReader;
import jadx.api.plugins.input.insns.InsnIndexType;
import jadx.core.dex.attributes.AType;
import jadx.core.dex.attributes.nodes.MethodOverrideAttr;
import jadx.core.dex.info.MethodInfo;
import jadx.core.dex.instructions.args.ArgType;
import jadx.core.dex.nodes.ClassNode;
import jadx.core.dex.nodes.FieldNode;
import jadx.core.dex.nodes.MethodNode;
import jadx.core.dex.nodes.RootNode;

/**
 * Writes what jadx knows about an app's classes and who uses what, without decompiling.
 *
 * Run from source by callgraph.py: java -cp jadx-all.jar JadxIndex.java app.apk out.tsv
 *
 * One record per line, fields separated by tabs, lists by spaces. Ids are positions.
 *   C id name super interfaces users(classes) users(methods)
 *   M id class name signature static users(methods) overrides(methods)
 *   F id class name static users(methods)
 *   K method calls      each call: an M id, or a signature for code outside the app
 *   S name ancestors    a framework class and everything it extends or implements
 */
public class JadxIndex {
	private static final Map<ClassNode, Integer> CLASSES = new IdentityHashMap<>();
	private static final Map<MethodNode, Integer> METHODS = new IdentityHashMap<>();
	private static BufferedWriter out;

	public static void main(String[] argv) throws Exception {
		JadxArgs args = new JadxArgs();
		args.getInputFiles().add(new File(argv[0]));
		args.setSkipResources(true);
		Path target = Path.of(argv[1]);
		try (JadxDecompiler jadx = new JadxDecompiler(args);
				BufferedWriter writer = Files.newBufferedWriter(target, StandardCharsets.UTF_8)) {
			out = writer;
			jadx.load();
			write(jadx.getRoot(), jadx.getClassesWithInners());
		}
		// jadx may leave worker threads behind.
		System.exit(0);
	}

	private static void write(RootNode root, List<JavaClass> javaClasses) throws Exception {
		List<ClassNode> classes = new ArrayList<>();
		List<MethodNode> methods = new ArrayList<>();
		for (JavaClass javaClass : javaClasses) {
			ClassNode cls = javaClass.getClassNode();
			if (CLASSES.putIfAbsent(cls, classes.size()) == null) {
				classes.add(cls);
			}
		}
		for (ClassNode cls : classes) {
			for (MethodNode mth : cls.getMethods()) {
				METHODS.put(mth, methods.size());
				methods.add(mth);
			}
		}
		Set<String> framework = new TreeSet<>();
		int fieldId = 0;
		for (ClassNode cls : classes) {
			int id = CLASSES.get(cls);
			List<String> interfaces = new ArrayList<>();
			for (ArgType type : cls.getInterfaces()) {
				interfaces.add(typeName(root, type, framework));
			}
			ArgType parent = cls.getSuperClass();
			record("C", id, cls.getFullName(), parent == null ? "" : typeName(root, parent, framework),
					String.join(" ", interfaces), ids(CLASSES, cls.getUseIn()), ids(METHODS, cls.getUseInMth()));
			for (FieldNode fld : cls.getFields()) {
				record("F", fieldId++, id, fld.getAlias(), fld.isStatic() ? 1 : 0, ids(METHODS, fld.getUseIn()));
			}
		}
		for (MethodNode mth : methods) {
			MethodInfo info = mth.getMethodInfo();
			MethodOverrideAttr override = mth.get(AType.METHOD_OVERRIDE);
			record("M", METHODS.get(mth), CLASSES.get(mth.getParentClass()), mth.getAlias(), signature(info),
					mth.getAccessFlags().isStatic() ? 1 : 0, ids(METHODS, mth.getUseIn()),
					override == null ? "" : ids(METHODS, override.getRelatedMthNodes()));
		}
		for (MethodNode mth : methods) {
			Set<String> calls = calls(root, mth);
			if (!calls.isEmpty()) {
				record("K", METHODS.get(mth), String.join(" ", calls));
			}
		}
		for (String name : framework) {
			record("S", name, String.join(" ", new TreeSet<>(root.getClsp().getSuperTypes(name))));
		}
	}

	private static Set<String> calls(RootNode root, MethodNode mth) {
		Set<String> calls = new LinkedHashSet<>();
		ICodeReader code = mth.getCodeReader();
		if (code == null) {
			return calls;
		}
		try {
			code.visitInstructions(insn -> {
				insn.decode();
				if (insn.getIndexType() != InsnIndexType.METHOD_REF) {
					return;
				}
				MethodInfo info = MethodInfo.fromRef(root, insn.getIndexAsMethod());
				MethodNode node = root.resolveMethod(info);
				Integer id = node == null ? null : METHODS.get(node);
				calls.add(id != null ? id.toString()
						: info.getDeclClass().getAliasFullName() + "." + info.getName() + signature(info));
			});
		} catch (Exception e) {
			calls.add("!");	// unreadable bytecode: the list is incomplete
		}
		return calls;
	}

	private static String typeName(RootNode root, ArgType type, Set<String> framework) {
		ClassNode node = root.resolveClass(type);
		if (node != null) {
			return node.getFullName();
		}
		framework.add(type.getObject());
		return type.getObject();
	}

	/** (parameter types)return type, with the names jadx shows. */
	private static String signature(MethodInfo info) {
		List<String> params = new ArrayList<>();
		for (ArgType type : info.getArgumentsTypes()) {
			params.add(type.toString());
		}
		return "(" + String.join(",", params) + ")" + info.getReturnType();
	}

	private static <T> String ids(Map<T, Integer> known, Collection<? extends T> nodes) {
		StringBuilder sb = new StringBuilder();
		for (Object id : nodes.stream().map(known::get).filter(id -> id != null).distinct().toArray()) {
			sb.append(sb.length() == 0 ? "" : " ").append(id);
		}
		return sb.toString();
	}

	private static void record(Object... fields) throws Exception {
		for (int i = 0; i < fields.length; i++) {
			if (i > 0) {
				out.write('\t');
			}
			out.write(String.valueOf(fields[i]).replaceAll("[\\t\\r\\n]", "?"));
		}
		out.write('\n');
	}
}
