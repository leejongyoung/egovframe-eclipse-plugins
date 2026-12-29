package egovframework.boot.dev.imp.ide.wizards.operation;

import java.io.IOException;
import java.nio.file.Files;
import java.nio.file.Path;
import java.util.zip.ZipEntry;
import java.util.zip.ZipFile;
import java.util.zip.ZipOutputStream;

import org.eclipse.core.runtime.CoreException;
import org.eclipse.core.runtime.IStatus;
import org.eclipse.core.runtime.MultiStatus;
import org.eclipse.core.runtime.OperationCanceledException;
import org.eclipse.core.runtime.Status;

public class MsaProjectChecksTest {
    private static final String PLUGIN = "org.eclipse.buildship.core";

    public static void main(String[] args) throws Exception {
        Path target = Path.of(args[1], "project");
        Path incomplete = Path.of(args[1], "incomplete.zip");
        for (String onlyEntry : new String[] { "build.gradle", "settings.gradle" }) {
            try (var out = new ZipOutputStream(Files.newOutputStream(incomplete))) {
                out.putNextEntry(new ZipEntry(onlyEntry));
            }
            try (var zip = new ZipFile(incomplete.toFile())) {
                expectRejected(zip, target, "incomplete.zip");
            }
        }
        try (var zip = new ZipFile(Path.of(args[0], "msa-discovery.zip").toFile())) {
            MsaProjectChecks.checkBeforeCreation(zip, target);
            Files.createDirectory(target);
            MsaProjectChecks.checkBeforeCreation(zip, target);
            Path existing = Files.writeString(target.resolve("settings.gradle"), "local settings");
            expectRejected(zip, target, target.toString());
            if (!Files.readString(existing).equals("local settings")) throw new AssertionError("Lost existing settings");
        }

        IStatus warning = new Status(IStatus.WARNING, PLUGIN, "Deprecated option");
        IStatus failure = new Status(IStatus.WARNING, PLUGIN, "Connection failed", new IOException());
        MsaProjectChecks.checkSynchronization(Status.OK_STATUS);
        MsaProjectChecks.checkSynchronization(warning);
        expectFailure(new Status(IStatus.ERROR, PLUGIN, "Sync failed"));
        expectFailure(failure);
        expectFailure(new MultiStatus(PLUGIN, 0, new IStatus[] { warning, failure }, "Problems", null));
        for (IStatus canceled : new IStatus[] { Status.CANCEL_STATUS,
                new Status(IStatus.WARNING, PLUGIN, "Canceled", new OperationCanceledException()) }) {
            try {
                MsaProjectChecks.checkSynchronization(canceled);
                throw new AssertionError("Cancellation treated as success");
            } catch (OperationCanceledException expected) {
                // Must not report cancellation as a core failure.
            }
        }
        System.out.println("Passed MSA template, destination, synchronization failure and cancellation checks");
    }

    private static void expectRejected(ZipFile zip, Path target, String detail) throws IOException {
        try {
            MsaProjectChecks.checkBeforeCreation(zip, target);
            throw new AssertionError("Creation should have stopped: " + detail);
        } catch (IOException e) {
            if (!e.getMessage().contains(detail)) throw e;
        }
    }

    private static void expectFailure(IStatus status) throws Exception {
        try {
            MsaProjectChecks.checkSynchronization(status);
            throw new AssertionError("Synchronization failure ignored: " + status);
        } catch (CoreException e) {
            if (!e.getStatus().matches(IStatus.ERROR) && e.getStatus().getException() == null) throw e;
        }
    }
}
