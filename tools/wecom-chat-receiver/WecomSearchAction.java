/** Set one empty WeCom global-search field. No click or message-editor action. */
public final class WecomSearchAction {
    static final String PACKAGE = "com.tencent.wework";

    static Object root(Object automation) throws Exception {
        for (int attempt = 0; ; attempt++) {
            try { return WecomWindowSnapshot.root(automation); }
            catch (IllegalStateException error) {
                if (attempt == 3 || !"no_root".equals(error.getMessage())) throw error;
                Thread.sleep(400);
            }
        }
    }

    static String text(Object node) throws Exception {
        Object value = NativeElementsProbe.call(node, "getText");
        return value == null ? "" : value.toString();
    }

    static boolean empty(Object node) throws Exception {
        if (text(node).isEmpty()) return true;
        return text(node).equals("搜索") && "搜索，搜索框，空白".contentEquals(
            (CharSequence)NativeElementsProbe.call(node, "getContentDescription"));
    }

    public static void main(String[] args) {
        Object wrapper = null, current = null, editor = null;
        java.util.List<?> matches = java.util.Collections.emptyList();
        boolean connected = false, ok = false;
        try {
            if (args.length != 2 || args[0].length() > 4096) throw new IllegalStateException("argument_invalid");
            String field;
            if (args[1].equals("84802")) field = "m0f";
            else if (args[1].equals("86360")) field = "m0r";
            else throw new IllegalStateException("build_unsupported");
            byte[] raw = (byte[])Class.forName("android.util.Base64")
                .getMethod("decode", String.class, int.class).invoke(null, args[0], 0);
            String query = new String(raw, "UTF-8");
            if (query.isEmpty() || query.codePointCount(0, query.length()) > 200
                    || !query.equals(query.trim()) || query.matches("(?s).*\\p{C}.*"))
                throw new IllegalStateException("argument_invalid");
            Class<?> manager = Class.forName("android.hardware.display.DisplayManagerGlobal");
            Object display = manager.getMethod("getRealDisplay", int.class)
                .invoke(manager.getMethod("getInstance").invoke(null), 0);
            if (!Integer.valueOf(0).equals(NativeElementsProbe.call(display, "getRotation")))
                throw new IllegalStateException("rotation_unconfirmed");
            wrapper = Class.forName("com.android.uiautomator.core.UiAutomationShellWrapper").getConstructor().newInstance();
            NativeElementsProbe.call(wrapper, "connect"); connected = true;
            Object automation = NativeElementsProbe.call(wrapper, "getUiAutomation");
            current = root(automation);
            int window = (Integer)NativeElementsProbe.call(current, "getWindowId");
            if (window < 0) throw new IllegalStateException("window_unconfirmed");
            matches = (java.util.List<?>)current.getClass().getMethod("findAccessibilityNodeInfosByViewId", String.class)
                .invoke(current, PACKAGE + ":id/" + field);
            if (matches.size() != 1) throw new IllegalStateException("field_not_unique");
            editor = matches.get(0);
            String type = String.valueOf(NativeElementsProbe.call(editor, "getClassName"));
            if (!(type.equals("android.widget.EditText") || type.equals("android.widget.SearchView"))
                    || !PACKAGE.contentEquals((CharSequence)NativeElementsProbe.call(editor, "getPackageName"))
                    || !Boolean.TRUE.equals(NativeElementsProbe.call(editor, "isVisibleToUser"))
                    || !Boolean.TRUE.equals(NativeElementsProbe.call(editor, "isEnabled"))
                    || Boolean.TRUE.equals(NativeElementsProbe.call(editor, "isPassword"))
                    || !empty(editor)) throw new IllegalStateException("field_not_empty_or_unconfirmed");
            Object confirmed = root(automation);
            try {
                if (!Integer.valueOf(window).equals(NativeElementsProbe.call(confirmed, "getWindowId"))
                        || !Integer.valueOf(0).equals(NativeElementsProbe.call(display, "getRotation"))
                        || !empty(editor)) throw new IllegalStateException("window_changed");
            } finally { NativeElementsProbe.call(confirmed, "recycle"); }
            Class<?> bundleType = Class.forName("android.os.Bundle");
            Object bundle = bundleType.getConstructor().newInstance();
            bundleType.getMethod("putCharSequence", String.class, CharSequence.class)
                .invoke(bundle, "ACTION_ARGUMENT_SET_TEXT_CHARSEQUENCE", query);
            ok = Boolean.TRUE.equals(editor.getClass().getMethod("performAction", int.class, bundleType)
                .invoke(editor, 2097152, bundle));
            if (!ok) throw new IllegalStateException("action_rejected");
        } catch (Exception error) {
            String reason = error.getMessage();
            System.err.println("wecom_search_action_unconfirmed:"
                + (reason != null && reason.matches("[a-z_]+") ? reason : error.getClass().getSimpleName()));
        } finally {
            for (Object node : matches) try { NativeElementsProbe.call(node, "recycle"); } catch (Exception ignored) {}
            if (current != null) try { NativeElementsProbe.call(current, "recycle"); } catch (Exception ignored) {}
            if (connected) try { NativeElementsProbe.call(wrapper, "disconnect"); } catch (Exception error) { ok = false; }
        }
        if (ok) System.out.print("search_action_ok");
        System.exit(ok ? 0 : 1);
    }
}
