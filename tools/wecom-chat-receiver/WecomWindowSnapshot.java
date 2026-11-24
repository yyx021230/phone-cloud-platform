/** One read-only snapshot of WeCom's active portrait window without an idle wait. */
public final class WecomWindowSnapshot {
    private static final String PACKAGE = "com.tencent.wework";

    static Object root(Object automation) throws Exception {
        Object node = NativeElementsProbe.call(automation, "getRootInActiveWindow");
        if (node == null) throw new IllegalStateException("no_root");
        if (!PACKAGE.contentEquals((CharSequence) NativeElementsProbe.call(node, "getPackageName"))) {
            NativeElementsProbe.call(node, "recycle");
            throw new IllegalStateException("foreign_root");
        }
        return node;
    }

    public static void main(String[] args) {
        Object wrapper = null;
        boolean connected = false;
        String xml = null;
        try {
            Class<?> displayManager = Class.forName("android.hardware.display.DisplayManagerGlobal");
            Object global = displayManager.getMethod("getInstance").invoke(null);
            Object display = displayManager.getMethod("getRealDisplay", int.class).invoke(global, 0);
            if (!Integer.valueOf(0).equals(NativeElementsProbe.call(display, "getRotation")))
                throw new IllegalStateException("unproven_rotation");
            wrapper = Class.forName("com.android.uiautomator.core.UiAutomationShellWrapper").getConstructor().newInstance();
            NativeElementsProbe.call(wrapper, "connect");
            connected = true;
            wrapper.getClass().getMethod("setCompressedLayoutHierarchy", boolean.class).invoke(wrapper, false);
            Object automation = NativeElementsProbe.call(wrapper, "getUiAutomation");
            Object initial = null;
            for (int attempt = 0; attempt < 4; attempt++) {
                try { initial = root(automation); break; }
                catch (IllegalStateException e) {
                    if (attempt == 3 || !"no_root".equals(e.getMessage())) throw e;
                    Thread.sleep(400);
                }
            }
            int window = (Integer) NativeElementsProbe.call(initial, "getWindowId");
            if (window < 0) {
                NativeElementsProbe.call(initial, "recycle");
                throw new IllegalStateException("unproven_window");
            }
            String snapshot = new NativeElementsProbe.Reader(PACKAGE).read(new NativeElementsProbe.AndroidNode(initial));
            Object confirmed = root(automation);
            try {
                if (!Integer.valueOf(window).equals(NativeElementsProbe.call(confirmed, "getWindowId"))
                        || !Integer.valueOf(0).equals(NativeElementsProbe.call(display, "getRotation")))
                    throw new IllegalStateException("window_changed");
            } finally {
                NativeElementsProbe.call(confirmed, "recycle");
            }
            xml = snapshot.replace("<hierarchy data-source=\"xml\">", "<hierarchy rotation=\"0\">");
        } catch (Exception e) {
            String message = e.getMessage();
            System.err.println("wecom_native_snapshot_failed:" + e.getClass().getSimpleName() + ":"
                + (message != null && message.matches("[a-z_]+") ? message
                   : message != null && message.startsWith("native child missing") ? "missing_child" : "unproven"));
        } finally {
            if (connected) {
                try { NativeElementsProbe.call(wrapper, "disconnect"); }
                catch (Exception e) {
                    xml = null;
                    System.err.println("wecom_native_disconnect_failed");
                }
            }
        }
        if (xml != null) System.out.print(xml);
        System.exit(xml == null ? 1 : 0);
    }
}
