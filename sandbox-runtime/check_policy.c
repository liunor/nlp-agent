/* Build-only check. Run a fixed Python smoke test with the candidate filter. */
#include <kafel.h>
#include <linux/filter.h>
#include <linux/seccomp.h>
#include <stdio.h>
#include <sys/prctl.h>
#include <unistd.h>

int main(void) {
    struct sock_fprog filter = {0};
    kafel_ctxt_t ctx = kafel_ctxt_create();
    kafel_set_input_file(ctx, stdin);
    if (kafel_compile(ctx, &filter)) {
        fprintf(stderr, "%s\n", kafel_error_msg(ctx));
        return 1;
    }
    kafel_ctxt_destroy(&ctx);
    if (prctl(PR_SET_NO_NEW_PRIVS, 1, 0, 0, 0) ||
        prctl(PR_SET_SECCOMP, SECCOMP_MODE_FILTER, &filter)) {
        perror("Cannot install test filter");
        return 1;
    }
    execl("/usr/local/bin/python3", "python3", "-I", "-B", "-c",
          "import csv, os, pathlib, runpy, socket\n"
          "assert list(csv.reader(['42'])) == [['42']]\n"
          "try: socket.socket()\n"
          "except PermissionError: pass\n"
          "else: raise AssertionError('socket was allowed')\n"
          "try: os.fork()\n"
          "except PermissionError: pass\n"
          "else: os._exit(1)\n"
          "print('base policy smoke passed')", (char *)NULL);
    perror("Cannot start test interpreter");
    return 1;
}
