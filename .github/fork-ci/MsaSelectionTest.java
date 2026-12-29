import java.io.IOException;
import java.nio.charset.StandardCharsets;
import java.nio.file.Path;
import java.util.ArrayList;
import java.util.List;
import java.util.ResourceBundle;
import java.util.concurrent.TimeUnit;
import java.util.zip.ZipFile;

import org.eclipse.swt.SWT;
import org.eclipse.swt.layout.FillLayout;
import org.eclipse.swt.widgets.Button;
import org.eclipse.swt.widgets.Composite;
import org.eclipse.swt.widgets.Control;
import org.eclipse.swt.widgets.Display;
import org.eclipse.swt.widgets.Shell;
import org.eclipse.swt.widgets.Text;

import egovframework.boot.dev.imp.ide.wizards.model.NewProjectContext;
import egovframework.boot.dev.imp.ide.wizards.pages.TemplateMSAProjectSelectPage;

public final class MsaSelectionTest {
    private record Template(String key, String project) {}

    private static final List<Template> TEMPLATES = List.of(
        new Template("Discovery", "msa-discovery"),
        new Template("Config", "msa-config"),
        new Template("Gateway", "msa-apigateway"),
        new Template("Board", "msa-board-service"),
        new Template("Portal", "msa-portal-service"),
        new Template("User", "msa-user-service"),
        new Template("ReserveCheck", "msa-reserve-check-service"),
        new Template("ReserveItem", "msa-reserve-item-service"),
        new Template("ReserveRequest", "msa-reserve-request-service")
    );
    private final ResourceBundle messages = ResourceBundle.getBundle("egovframework.boot.dev.imp.ide.common.messages");
    private final NewProjectContext context = new NewProjectContext();
    private final List<Button> radios = new ArrayList<>();
    private Text preview;

    public static void main(String[] args) throws Exception {
        Display display = new Display();
        try {
            new MsaSelectionTest().run(display, Path.of(args[0]));
        } finally {
            display.dispose();
        }
    }

    private void run(Display display, Path examples) throws Exception {
        // Host just the production JFace page, without starting the Eclipse workspace or WTP.
        Shell shell = new Shell(display);
        shell.setText("MsaSelectionTest");
        shell.setLayout(new FillLayout());
        var page = new TemplateMSAProjectSelectPage("basePage", context);
        page.createControl(shell);
        findControls((Composite) page.getControl());
        expect("template count", TEMPLATES.size(), radios.size());
        shell.setSize(900, 650);
        shell.open();
        input("search", "--sync", "--onlyvisible", "--name", "MsaSelectionTest", "windowfocus", "--sync");
        check(0, "default");
        click(0);

        // GTK moves focus with an arrow; Space activates the focused radio.
        int last = radios.size() - 1;
        for (int i = 1; i <= last; i++) {
            input("key", "Right", "space");
            check(i, "keyboard");
        }
        for (int i = last - 1; i >= 0; i--) {
            click(i);
        }
        click(last);
        for (int i = last - 1; i >= 0; i--) {
            input("key", "Left", "space");
            check(i, "keyboard");
        }
        for (Template template : TEMPLATES) {
            try (var zip = new ZipFile(examples.resolve(template.project() + ".zip").toFile())) {
                var settings = zip.getEntry("settings.gradle");
                if (settings == null) throw new AssertionError("Missing settings.gradle in " + zip.getName());
                String script = new String(zip.getInputStream(settings).readAllBytes(), StandardCharsets.UTF_8);
                String root = "rootProject.name = '" + template.project() + "'";
                if (!script.contains(root)) throw new AssertionError(zip.getName() + ": expected " + root);
            }
        }
        shell.close();
        System.out.println("Passed MSA mouse, keyboard, preview, title and ZIP/project checks on Java " + Runtime.version());
    }

    private void findControls(Composite parent) {
        for (Control child : parent.getChildren()) {
            if (child instanceof Button b && (b.getStyle() & SWT.RADIO) != 0) radios.add(b);
            if (child instanceof Text text && (text.getStyle() & SWT.READ_ONLY) != 0) preview = text;
            if (child instanceof Composite group) findControls(group);
        }
    }

    private void click(int index) throws Exception {
        Button button = radios.get(index);
        var point = button.toDisplay(10, button.getSize().y / 2);
        input("mousemove", Integer.toString(point.x), Integer.toString(point.y), "click", "--delay", "1", "1");
        check(index, "mouse");
    }

    private static void input(String... args) throws IOException, InterruptedException {
        ProcessBuilder command = new ProcessBuilder("xdotool");
        command.command().addAll(List.of(args));
        Process process = command.inheritIO().start();
        Display display = Display.getCurrent();
        // Let GTK map the shell and handle events while xdotool waits for focus or sends keys.
        boolean done;
        do {
            done = process.waitFor(5, TimeUnit.MILLISECONDS);
            while (display.readAndDispatch()) {
                // Drain queued SWT events before checking the resulting selection.
            }
        } while (!done);
        expect(command.command().toString(), 0, process.exitValue());
    }

    private void check(int index, String action) {
        Template template = TEMPLATES.get(index);
        String label = action + " " + template.key() + ": ";
        for (int i = 0; i < radios.size(); i++) {
            expect(label + radios.get(i).getText(), i == index, radios.get(i).getSelection());
        }
        String key = "wizardspagesBootTemplateMSAProjectCreationPage" + template.key();
        expect(label + "radio", messages.getString(key + "Title"), radios.get(index).getText());
        expect(label + "create example", true, context.isCreateExample());
        expect(label + "archive", template.project() + ".zip", context.getDefaultExampleFile());
        expect(label + "title", messages.getString("bootTemplateMSAProjectSelectPage" + template.key()),
            context.getTemplateProjectTitle());
        expect(label + "preview", messages.getString(key + "Desc"), preview.getText());
    }

    private static void expect(String label, Object expected, Object actual) {
        if (!expected.equals(actual)) {
            throw new AssertionError(label + ": expected " + expected + ", got " + actual);
        }
    }
}
