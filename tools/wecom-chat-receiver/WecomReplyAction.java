/** One guarded editor action. The Python sender owns the device lease and send claim. */
public final class WecomReplyAction {
    static final String PACKAGE = "com.tencent.wework";

    static String decode(String value) throws Exception {
        if (value.length() > 4096) throw new IllegalStateException("argument_bound");
        byte[] raw = (byte[])Class.forName("android.util.Base64")
            .getMethod("decode", String.class, int.class).invoke(null, value, 0);
        return new String(raw, "UTF-8");
    }

    static String text(Object node) throws Exception {
        Object value = NativeElementsProbe.call(node, "getText");
        return value == null ? "" : value.toString();
    }

    static Object freshRoot(Object automation) throws Exception {
        for (int attempt = 0; ; attempt++) {
            try { return WecomWindowSnapshot.root(automation); }
            catch (IllegalStateException error) {
                if (attempt == 3 || !"no_root".equals(error.getMessage())) throw error;
                Thread.sleep(400);
            }
        }
    }

    static Object unique(Object root, String id, String type, java.util.List<Object> owned) throws Exception {
        java.util.List<?> matches = (java.util.List<?>)root.getClass()
            .getMethod("findAccessibilityNodeInfosByViewId", String.class).invoke(root, PACKAGE + ":id/" + id);
        owned.addAll(matches);
        if (matches.size() != 1) throw new IllegalStateException("element_not_unique");
        Object node = matches.get(0);
        if (!Boolean.TRUE.equals(NativeElementsProbe.call(node, "isVisibleToUser"))
                || !Boolean.TRUE.equals(NativeElementsProbe.call(node, "isEnabled"))
                || !PACKAGE.contentEquals((CharSequence)NativeElementsProbe.call(node, "getPackageName"))
                || !type.contentEquals((CharSequence)NativeElementsProbe.call(node, "getClassName")))
            throw new IllegalStateException("element_unconfirmed");
        return node;
    }

    public static void main(String[] args) {
        Object wrapper = null, root = null;
        boolean connected = false, ok = false;
        java.util.List<Object> owned = new java.util.ArrayList<>();
        try {
            if (args.length != 5 || !(args[0].equals("set") || args[0].equals("click")))
                throw new IllegalStateException("invalid_operation");
            String titleId, editorId, sendId;
            if (args[4].equals("84802")) { titleId="o6j"; editorId="iu5"; sendId="iu1"; }
            else if (args[4].equals("86360")) { titleId="o6v"; editorId="iue"; sendId="iua"; }
            else throw new IllegalStateException("build_unsupported");
            String lead = decode(args[1]), before = decode(args[2]), value = decode(args[3]);
            if (lead.isEmpty() || lead.codePointCount(0, lead.length()) > 200 || lead.matches("(?s).*\\p{C}.*") || before.length() > 256
                    || value.codePointCount(0, value.length()) > 100)
                throw new IllegalStateException("invalid_arguments");
            Class<?> displayManager = Class.forName("android.hardware.display.DisplayManagerGlobal");
            Object global = displayManager.getMethod("getInstance").invoke(null);
            Object display = displayManager.getMethod("getRealDisplay", int.class).invoke(global, 0);
            if (!Integer.valueOf(0).equals(NativeElementsProbe.call(display, "getRotation")))
                throw new IllegalStateException("rotation_unconfirmed");
            wrapper = Class.forName("com.android.uiautomator.core.UiAutomationShellWrapper").getConstructor().newInstance();
            NativeElementsProbe.call(wrapper, "connect"); connected = true;
            Object automation = NativeElementsProbe.call(wrapper, "getUiAutomation");
            root = freshRoot(automation);
            int window = (Integer)NativeElementsProbe.call(root, "getWindowId");
            if (window < 0) throw new IllegalStateException("window_unconfirmed");
            Object title = unique(root, titleId, "android.widget.TextView", owned);
            Object editor = unique(root, editorId, "android.widget.EditText", owned);
            if (!text(title).equals(lead) || !text(editor).equals(before)
                    || Boolean.TRUE.equals(NativeElementsProbe.call(editor, "isPassword")))
                throw new IllegalStateException("recipient_or_text_changed");
            Object button = null;
            if (args[0].equals("click")) {
                if (before.isEmpty() || before.equals("发消息或按住...") || !value.isEmpty())
                    throw new IllegalStateException("empty_send");
                button = unique(root, sendId, "android.widget.Button", owned);
                if (!text(button).equals("发送") || !Boolean.TRUE.equals(NativeElementsProbe.call(button, "isClickable")))
                    throw new IllegalStateException("send_unconfirmed");
            }
            Object confirmed = freshRoot(automation);
            try {
                if (!Integer.valueOf(window).equals(NativeElementsProbe.call(confirmed, "getWindowId"))
                        || !Integer.valueOf(0).equals(NativeElementsProbe.call(display, "getRotation")))
                    throw new IllegalStateException("window_changed");
            } finally { NativeElementsProbe.call(confirmed, "recycle"); }
            if (!text(editor).equals(before) || !text(title).equals(lead))
                throw new IllegalStateException("recipient_or_text_changed");
            if (button != null) {
                ok = Boolean.TRUE.equals(button.getClass().getMethod("performAction", int.class).invoke(button, 16));
            } else {
                Class<?> type = Class.forName("android.os.Bundle");
                Object bundle = type.getConstructor().newInstance();
                type.getMethod("putCharSequence", String.class, CharSequence.class)
                    .invoke(bundle, "ACTION_ARGUMENT_SET_TEXT_CHARSEQUENCE", value);
                ok = Boolean.TRUE.equals(editor.getClass().getMethod("performAction", int.class, type)
                    .invoke(editor, 2097152, bundle));
            }
            if (!ok) throw new IllegalStateException("action_rejected");
        } catch (Exception error) {
            String reason = error.getMessage();
            System.err.println("wecom_reply_action_unconfirmed:"
                + (reason != null && reason.matches("[a-z_]+") ? reason : error.getClass().getSimpleName()));
        } finally {
            for (Object node : owned) try { NativeElementsProbe.call(node, "recycle"); } catch (Exception ignored) {}
            if (root != null) try { NativeElementsProbe.call(root, "recycle"); } catch (Exception ignored) {}
            if (connected) try { NativeElementsProbe.call(wrapper, "disconnect"); } catch (Exception error) { ok = false; }
        }
        if (ok) System.out.print("reply_action_ok");
        System.exit(ok ? 0 : 1);
    }
}
